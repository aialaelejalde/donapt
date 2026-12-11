"""Evaluate technical requirements and reported equipment condition
using deterministic compatibility rules.
"""


from decimal import Decimal

from backend.compatibility.schema import Finding
from backend.technical_extraction.catalogue import PARAMETERS
from backend.technical_extraction.schema import NumericSpecification, RangeValue, SetValue, numeric_items
from backend.technical_extraction.units import is_humidity_point_unit, normalize_measurement

REPORTED_CONDITION = "reported_condition"

_ENVIRONMENT = {
    "operating_temperature": ("outdoor_temperature_c", "indoor_temperature_control", "°C"),
    "operating_humidity": ("outdoor_humidity_pct", "indoor_humidity_control", "%"),
    "operating_altitude": ("altitude_m", None, "m"),
}
_CONDITION = {
    "new": ("compatible", "The equipment is reported as new."),
    "used_functional": ("compatible", "The used equipment is reported to work."),
    "used_with_faults_or_nonfunctional": ("potential_risk", "The equipment is reported to have faults or not work."),
    "used_unknown_functionality": ("not_confirmed", "It is not known whether the used equipment works."),
    "unknown": ("not_confirmed", "The condition of the equipment is not known."),
}


def reported_condition(answers, requirement_id=REPORTED_CONDITION):
    """Assign a compatibility status based on the reported equipment condition."""
    status, reason = _CONDITION[answers["equipment_condition"]]
    return Finding(requirement_id, "applicable", status, reason, ("form:equipment_condition",), "python")


def direct_scope(requirement):
    """Check whether a documented requirement applies to the entire equipment without conditions, alternatives or contradictions."""
    return (
        requirement.applicability == "applicable"
        and requirement.subject is None
        and not requirement.conditions
        and requirement.conflict_group is None
        and requirement.alternative_group is None
        and bool(requirement.evidence)
    )


def evaluate(requirement_id, requirements, answers, environment):
    """Evaluate a technical requirement using deterministic rules or return None if contextual evaluation is needed."""
    requirement = requirements[requirement_id]
    parameter, value = requirement.parameter, requirement.value
    if not direct_scope(requirement) or requirement.obligation not in {
        "required", "recommended",
    }:
        return None
    notes = any(answers[field].strip() for field in ("equipment_notes", "facility_notes"))
    evidence = tuple(f"doc:{requirement_id}:{i}" for i in range(len(requirement.evidence)))

    def finding(status, reason, *additional):
        return Finding(requirement_id, "applicable", status, reason, evidence + additional, "python")

    def unmet():
        return "incompatible" if requirement.obligation == "required" else "potential_risk"

    if parameter == "electricity_required" and value in ("yes", "no"):
        observed = answers["electricity_supply"]
        if observed == "unknown" and value == "yes":
            if notes:
                return None
            return finding("not_confirmed", "Electricity availability is not known.", "form:electricity_supply")
        if value == "no":
            return finding("compatible", "The equipment does not require an external electricity supply.")
        status = unmet() if observed == "none" else "compatible"
        reason = "The facility reports no electricity." if observed == "none" else "The facility reports an electricity supply."
        return finding(status, reason, "form:electricity_supply")

    if parameter not in {"voltage", "frequency", *_ENVIRONMENT} or isinstance(value, str):
        return None
    if isinstance(value, RangeValue) and value.tolerance is not None:
        return None
    isolated = isinstance(value, NumericSpecification) and value.tolerance is None
    if parameter in _ENVIRONMENT and isolated:
        return None
    if parameter == "voltage":
        current = [(key, item) for key, item in requirements.items()
                   if item.parameter == "current_type"
                   and item.value != "unknown"]
        if (len(current) != 1 or not direct_scope(current[0][1])
                or current[0][1].value != "AC" or set(current[0][1].models) != set(requirement.models)
                or answers.get("frequency") is None
                or any(item.unit.lower().replace(" ", "").endswith("dc") for item in numeric_items(value))):
            return None
        key, current_type = current[0]
        evidence += tuple(f"doc:{key}:{i}" for i in range(len(current_type.evidence)))
        evidence += ("form:frequency",)

    control = None
    if parameter in _ENVIRONMENT:
        field, control, unit = _ENVIRONMENT[parameter]
        observed = getattr(environment, field) if environment else None
        source = f"geo:{field}"
    else:
        observed = answers.get(parameter)
        unit = "V" if parameter == "voltage" else "Hz"
        source = f"form:{parameter}"
    if observed is None:
        if notes:
            return None
        return finding("not_confirmed", "The information needed for this comparison is not available.")
    quantity = PARAMETERS[parameter].quantity
    try:
        low, high = observed if isinstance(observed, tuple) else (observed, observed)
        low = normalize_measurement(low, unit, quantity=quantity).value
        high = normalize_measurement(high, unit, quantity=quantity).value
        matches = _matches(value, quantity, low, high)
    except (ValueError, ArithmeticError):
        return None
    if isolated and not matches:
        return None
    observed_text = f"{low} {unit}" if low == high else f"{low} to {high} {unit}"
    if control:
        controlled = answers[control] == "yes"
        status = ("compatible" if controlled else "not_confirmed") if matches else (
            "not_confirmed" if controlled else "potential_risk")
        comparison = "within" if matches else "outside"
        indoor = "reported" if controlled else "not confirmed"
        return finding(status, f"Outdoor estimates ({observed_text}) are {comparison} the documented limits. "
                       f"Indoor control is {indoor}; these are not indoor measurements.", source, f"form:{control}")
    comparison = "meets" if matches else "does not meet"
    label = "Estimated altitude" if parameter == "operating_altitude" else f"Reported main supply {parameter}"
    return finding("compatible" if matches else unmet(),
                   f"{label} ({observed_text}) {comparison} the documented requirement.", source)


def _normalize(item, quantity):
    return normalize_measurement(item.value, item.unit, quantity=quantity).value


def _deviation(item, amount, unit, quantity):
    """Convert a tolerance to an absolute deviation in the standard unit."""
    if is_humidity_point_unit(unit) and quantity == "relative_humidity":
        return Decimal(str(amount))
    if unit.strip().casefold() in {"%", "percent", "percentage", "per cent"}:
        amount = abs(Decimal(str(item.value))) * Decimal(str(amount)) / 100
        unit = item.unit
    return normalize_measurement(amount, unit, quantity=quantity, deviation=True).value


def _bound(item, tolerance, quantity, lower):
    """Calculate a numerical limit after applying its tolerance and preserve its inclusivity."""
    if item is None:
        return None
    value = _normalize(item, quantity)
    if tolerance is not None:
        amount = tolerance.lower if lower else tolerance.upper
        delta = _deviation(item, amount, tolerance.unit, quantity)
        value = value - delta if lower else value + delta
    return value, getattr(item, "inclusive", True)


def _contains(bounds, low, high):
    """Check whether the observed values fall within the specified limits."""
    lower, upper = bounds
    return (
        (lower is None or low > lower[0] or (low == lower[0] and lower[1]))
        and (upper is None or high < upper[0] or (high == upper[0] and upper[1]))
    )


def _matches(value, quantity, low, high):
    """Check whether the full observed range is covered by the permitted values, ranges and tolerances."""
    if isinstance(value, RangeValue):
        return _contains((
            _bound(value.min, None, quantity, True),
            _bound(value.max, None, quantity, False),
        ), low, high)
    members = value.values if isinstance(value, SetValue) else (value,)
    bands = sorted(
        (_bound(item, item.tolerance, quantity, True)[0],
         _bound(item, item.tolerance, quantity, False)[0])
        for item in members
    )
    start, end = bands[0]
    for next_start, next_end in bands[1:]:
        if next_start > end:
            if start <= low <= high <= end:
                return True
            start = next_start
            end = next_end
        else:
            end = max(end, next_end)
    return start <= low <= high <= end
