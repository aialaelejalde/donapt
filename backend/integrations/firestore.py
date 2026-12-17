"""Connect the backend to Firestore to read and update assessment counts and API spending."""

import os
from copy import deepcopy
from threading import Lock
from time import monotonic

import requests


class StoreUnavailable(Exception):
    pass


class TransactionConflict(Exception):
    pass


class Firestore:
    """Send Firestore requests with a Firebase ID token."""

    def __init__(self):
        self._project = os.environ.get("FIREBASE_PROJECT_ID", "")
        self._database = f"projects/{self._project}/databases/(default)"
        self._url = f"https://firestore.googleapis.com/v1/{self._database}/documents"
        self._lock = Lock()
        self._token = ""
        self._expires = 0

    def _identity(self):
        with self._lock:
            if monotonic() < self._expires:
                return self._token
            key = os.environ.get("FIREBASE_API_KEY")
            email = os.environ.get("FIREBASE_EMAIL")
            password = os.environ.get("FIREBASE_PASSWORD")
            if not all((key, email, password, self._project)):
                raise StoreUnavailable()
            started = monotonic()
            reply = _request("https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
                             params={"key": key}, json={"email": email, "password": password,
                                                       "returnSecureToken": True})
            try:
                self._token = reply["idToken"]
                self._expires = started + int(reply["expiresIn"]) - 60
            except (KeyError, TypeError, ValueError):
                raise StoreUnavailable() from None
            return self._token

    def _post(self, method, body):
        return _request(f"{self._url}:{method}", json=body,
                        headers={"Authorization": f"Bearer {self._identity()}"})

    def transact(self, operation):
        """Retry database changes only. The operation must be safe to repeat."""
        for _ in range(4):
            records = Transaction(self)
            result = operation(records)
            writes = records.changes()
            if not writes:
                return result
            try:
                self._post("commit", {"writes": writes})
                return result
            except (TransactionConflict, StoreUnavailable):
                # The commit may have succeeded even if its response was lost.
                continue
        raise StoreUnavailable()

    def expired(self, now):
        query = {"from": [{"collectionId": "usage_reservations"}], "limit": 20,
                 "where": {"fieldFilter": {"field": {"fieldPath": "expires"}, "op": "LESS_THAN_OR_EQUAL",
                                           "value": {"integerValue": str(now)}}}}
        try:
            reply = self._post("runQuery", {"structuredQuery": query})
            rows = reply if isinstance(reply, list) else [reply]
            return [row["document"]["name"].rsplit("/documents/", 1)[1]
                    for row in rows if "document" in row]
        except (KeyError, TypeError, IndexError, TransactionConflict):
            raise StoreUnavailable() from None


class Transaction:
    """Collect document writes for one Firestore transaction."""

    def __init__(self, store):
        self._store = store
        self._reads = {}
        self._updates = {}

    def get(self, path):
        if path not in self._reads:
            self._read(path)
        values, _ = self._reads[path]
        return deepcopy(values)

    def put(self, path, values):
        if path not in self._reads:
            self._read(path)
        self._updates[path] = {key: _encode(value) for key, value in values.items()}

    def changes(self):
        writes = []
        for path, (_, condition) in self._reads.items():
            name = self._name(path)
            operation = ({"update": {"name": name, "fields": self._updates[path]}}
                         if path in self._updates else {"verify": name})
            writes.append({**operation, "currentDocument": condition})
        return writes

    def _name(self, path):
        return f"{self._store._database}/documents/{path}"

    def _read(self, path):
        name = self._name(path)
        try:
            reply = self._store._post("batchGet", {"documents": [name]})
            row, = reply if isinstance(reply, list) else [reply]
            if row.get("missing") == name:
                self._reads[path] = ({}, {"exists": False})
                return
            document = row["found"]
            if document["name"] != name or not document["updateTime"]:
                raise StoreUnavailable()
            values = {key: _decode(value) for key, value in document.get("fields", {}).items()}
            self._reads[path] = (values, {"updateTime": document["updateTime"]})
        except (AttributeError, KeyError, TypeError, ValueError):
            raise StoreUnavailable() from None


def _encode(value):
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, dict):
        return {"mapValue": {"fields": {key: _encode(item) for key, item in value.items()}}}
    return {"stringValue": value}


def _decode(value):
    if "integerValue" in value:
        return int(value["integerValue"])
    if "mapValue" in value:
        return {key: _decode(item) for key, item in value["mapValue"].get("fields", {}).items()}
    return value["stringValue"]


def _request(url, **kwargs):
    try:
        response = requests.post(url, timeout=(3, 5), allow_redirects=False, **kwargs)
        if not 200 <= response.status_code < 300:
            if url.endswith("/documents:commit"):
                status = response.json().get("error", {}).get("status")
                if (response.status_code, status) in {
                    (409, "ABORTED"), (409, "ALREADY_EXISTS"), (400, "FAILED_PRECONDITION"),
                    (412, "FAILED_PRECONDITION"), (404, "NOT_FOUND"),
                }:
                    raise TransactionConflict()
            raise StoreUnavailable()
        return response.json()
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        raise StoreUnavailable() from None
