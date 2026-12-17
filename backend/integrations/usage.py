"""Manage assessment limits, budget reservations and API spending."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256
from threading import Lock
from time import monotonic
from uuid import uuid4

from backend.integrations.firestore import StoreUnavailable
from backend.integrations.processing_interruption import check_cancelled
from backend.settings import (
    GLOBAL_DAILY_LIMIT, INITIAL_RESERVATION, MONTHLY_BUDGET, RESERVATION_LIFETIME, VISITOR_DAILY_LIMIT,
)

_LOGGER = logging.getLogger(__name__)
_current_call_budget = ContextVar("call_budget", default=None)


class AssessmentLimit(Exception):
    pass


class DispatchExpired(StoreUnavailable):
    pass


class Usage:
    """Track assessment counts, reserved amounts and API costs."""

    def __init__(self, store, clock=lambda: datetime.now(UTC)):
        self.store = store
        self.clock = clock
        self._active = set()
        self._lock = Lock()

    def available(self, visitor):
        def check(tx):
            daily, personal, monthly = self._periods(visitor)
            self._check_admission(tx.get(daily), tx.get(personal), tx.get(monthly))
        self.store.transact(check)

    def admit(self, visitor, key, lease):
        receipt = "usage_receipts/" + sha256(f"{visitor}:{key}".encode()).hexdigest()

        def admit(tx):
            saved = tx.get(receipt)
            if saved:
                if saved["lease"] != lease:
                    raise AssessmentLimit()
                if tx.get(lease).get("expires", 0) <= self._timestamp():
                    raise AssessmentLimit()
                return
            daily, personal, monthly = self._periods(visitor)
            global_count, visitor_count, account = tx.get(daily), tx.get(personal), tx.get(monthly)
            self._check_admission(global_count, visitor_count, account)
            tx.put(daily, {"count": global_count.get("count", 0) + 1})
            tx.put(personal, {"count": visitor_count.get("count", 0) + 1})
            account["reserved"] = account.get("reserved", 0) + INITIAL_RESERVATION
            tx.put(monthly, account)
            tx.put(lease, self._reservation({monthly: INITIAL_RESERVATION}))
            tx.put(receipt, {"lease": lease})

        self.store.transact(admit)
        self.activate(lease)

    def activate(self, lease):
        with self._lock:
            self._active.add(lease)

    def open(self, lease):
        def open_reservation(tx):
            if not tx.get(lease):
                tx.put(lease, self._reservation({}))
        self.store.transact(open_reservation)
        self.activate(lease)

    def authorize(self, lease, call, maximum, provider="unknown"):
        """Reserve the maximum estimated cost and set the time limit for sending the API request."""
        def reserve(tx):
            self._live(reservation := tx.get(lease))
            if reservation["pending"]:
                if reservation["pending"]["id"] == call:
                    return reservation["expires"]
                raise StoreUnavailable()
            monthly = self._periods()[2]
            account = tx.get(monthly)
            self._live(reservation)
            held = reservation["held"].get(monthly, 0)
            extra = max(0, maximum - held)
            if _committed(account) + extra > MONTHLY_BUDGET:
                raise AssessmentLimit()
            reservation["held"][monthly] = held + extra
            reservation["pending"] = {"id": call, "maximum": maximum, "month": monthly, "provider": provider}
            tx.put(lease, reservation)
            if extra:
                account["reserved"] = account.get("reserved", 0) + extra
                tx.put(monthly, account)
            return reservation["expires"]
        expiry = self.store.transact(reserve)
        return monotonic() + (expiry - self.clock().timestamp())

    def settle(self, lease, call, amount):
        """Record the actual cost or the reserved amount if the cost is unknown."""
        def settle(tx):
            if tx.get(f"usage_calls/{call}"):
                return
            reservation = tx.get(lease)
            pending = reservation.get("pending", {})
            if pending.get("id") != call:
                raise StoreUnavailable()
            monthly = pending["month"]
            account = tx.get(monthly)
            cost = pending["maximum"] if amount is None else amount
            deducted = min(cost, pending["maximum"])
            account["spent"] = account.get("spent", 0) + cost
            account["reserved"] -= deducted
            reservation["held"][monthly] -= deducted
            reservation["pending"] = {}
            tx.put(monthly, account)
            tx.put(lease, reservation)
            _record_cost(tx, pending, cost, amount is None)
        self.store.transact(settle)

    def close(self, lease, replies=()):
        with self._lock:
            self._active.discard(lease)
        try:
            for old_lease, call, amount, _ in replies:
                if old_lease == lease:
                    self.settle(lease, call, amount)
            self._release(lease)
        except StoreUnavailable:
            _LOGGER.warning("Assessment reservation will be recovered after expiry.")

    def sweep(self):
        """Renew active reservations and recover unused money from expired reservations."""
        with self._lock:
            active = tuple(self._active)
        for lease in active:
            try:
                self.store.transact(lambda tx: self._renew(tx, lease))
            except StoreUnavailable:
                _LOGGER.warning("Could not renew an assessment reservation.")
        try:
            for lease in self.store.expired(self._timestamp()):
                self._release(lease, expired_only=True)
        except StoreUnavailable:
            _LOGGER.warning("Could not recover expired assessment reservations.")

    def _release(self, lease, *, expired_only=False):
        def release(tx):
            record = tx.get(lease)
            if "expires" not in record or (expired_only and record["expires"] > self._timestamp()):
                return
            pending = record["pending"]
            accounts = {month: tx.get(month) for month in record["held"]}
            for month, held in record["held"].items():
                accounts[month]["reserved"] = accounts[month].get("reserved", 0) - held
            if pending:
                month = pending["month"]
                cost = pending["maximum"]
                accounts[month]["spent"] = accounts[month].get("spent", 0) + cost
                _record_cost(tx, pending, cost, True)
            for month, account in accounts.items():
                tx.put(month, account)
            tx.put(lease, {"state": "closed"})
        self.store.transact(release)

    def _renew(self, tx, lease):
        record = tx.get(lease)
        now = self._timestamp()
        if record.get("expires", 0) > now:
            record["expires"] = now + RESERVATION_LIFETIME
            tx.put(lease, record)

    def _live(self, record):
        if record.get("expires", 0) <= self._timestamp():
            raise StoreUnavailable()

    def _timestamp(self):
        return int(self.clock().timestamp())

    def _reservation(self, held):
        return {"expires": self._timestamp() + RESERVATION_LIFETIME, "held": held, "pending": {}}

    def _periods(self, visitor=""):
        now = self.clock().astimezone(UTC)
        day = now.date().isoformat()
        return f"usage_days/{day}", f"usage_visitors/{day}_{visitor}", f"usage_months/{day[:7]}"

    @staticmethod
    def _check_admission(daily, personal, monthly):
        if (daily.get("count", 0) >= GLOBAL_DAILY_LIMIT or personal.get("count", 0) >= VISITOR_DAILY_LIMIT
                or _committed(monthly) + INITIAL_RESERVATION > MONTHLY_BUDGET):
            raise AssessmentLimit()


def new_reservation():
    return f"usage_reservations/{uuid4().hex}"


@contextmanager
def usage_scope(usage, lease, replies):
    token = _current_call_budget.set((usage, lease, replies) if usage is not None else None)
    try:
        yield
    finally:
        _current_call_budget.reset(token)


def budget_enabled():
    return _current_call_budget.get() is not None


def billable(send, maximum, measure, key):
    """Check and reserve the API cost before sending a request and record the cost afterward."""
    budget = _current_call_budget.get()
    if budget is None:
        return send(None)
    usage, lease, replies = budget
    check_cancelled()
    if key in replies:
        old_lease, call, amount, response = replies[key]
        usage.settle(old_lease, call, amount)
        del replies[key]
        return response
    call = uuid4().hex
    deadline = usage.authorize(lease, call, maximum, key[0])
    amount = 0
    try:
        check_cancelled()
        check_send_deadline(deadline)
        amount = None
        response = send(deadline)
        amount = measure(response)
        replies[key] = (lease, call, amount, response)
        return response
    except DispatchExpired:
        amount = 0
        raise
    finally:
        usage.settle(lease, call, amount)
        replies.pop(key, None)


def check_send_deadline(deadline):
    if deadline is not None and monotonic() >= deadline:
        raise DispatchExpired()


def _committed(account):
    return account.get("spent", 0) + account.get("reserved", 0)


def _record_cost(tx, pending, cost, unknown):
    tx.put(f"usage_calls/{pending['id']}", {
        "cost": cost, "month": pending["month"], "provider": pending["provider"],
        "basis": "reserved_maximum" if unknown else "reported_or_not_sent",
    })
