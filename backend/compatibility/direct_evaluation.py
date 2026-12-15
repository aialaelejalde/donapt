"""Evaluate technical requirements and reported equipment condition
using deterministic compatibility rules.
"""


from decimal import Decimal

from backend.compatibility.schema import Finding
from backend.technical_extraction.catalogue import PARAMETERS
from backend.technical_extraction.schema import NumericBound, NumericSpecification, RangeValue, SetValue, numeric_items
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


def evaluate(requirement_id, requirements, answers, environment, document_refs):
    """Evaluate a technical requirement using deterministic rules or return None if contextual evaluation is needed."""
    requirement = requirements[requirement_id]
    parameter, value = requirement.parameter, requirement.value
    if not _direct_scope(requirement) or requirement.obligation not in {
        "required", "recommended",
    }:
        return None
    notes = any(answers[field].strip() for field in ("equipment_notes", "facility_notes"))
    evidence = document_refs[requirement_id]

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
        if (len(current) != 1 or not _direct_scope(current[0][1])
                or current[0][1].value != "AC" or set(current[0][1].models) != set(requirement.models)
                or answers.get("frequency") is None
                or any(item.unit.lower().replace(" ", "").endswith("dc") for item in numeric_items(value))):
            return None
        key, _ = current[0]
        evidence += (*document_refs[key], "form:frequency")

    control = None
    if parameter in _ENVIRONMENT:
        field, control, unit = _ENVIRONMENT[parameter]
        observed = getattr(environment, field) if environment else None
        source = f"geo:{field}"
    else:
        observed = answers.get(parameter)
        unit = "V" if parameter == "voltage" else "Hz"
        source = f"form:{parameter}"
    limit_text = _describe_specification(value)
    if observed is None:
        if notes:
            return None
        return finding("not_confirmed", f"{limit_text} The value needed for this comparison is not available.")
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
        control_answer = answers[control]
        controlled = control_answer == "yes"
        status = ("compatible" if controlled else "not_confirmed") if matches else (
            "not_confirmed" if controlled else "potential_risk")
        comparison = "within" if matches else "outside"
        indoor = {
            "yes": "The facility reports indoor control.",
            "no": "The facility reports no indoor control.",
            "unknown": "It is not known if the facility has indoor control.",
        }[control_answer]
        return finding(status, f"{limit_text} Outdoor estimates ({observed_text}) are {comparison} the limits. "
                       f"{indoor} These are not indoor measurements.", source, f"form:{control}")
    comparison = "meets" if matches else "does not meet"
    label = "Estimated altitude" if parameter == "operating_altitude" else f"Reported main supply {parameter}"
    return finding("compatible" if matches else unmet(),
                   f"{limit_text} {label} ({observed_text}) {comparison} the requirement.", source)


def _direct_scope(requirement):
    """Check if the requirement can be compared without interpreting its scope."""
    return (
        requirement.applicability == "applicable"
        and requirement.subject is None
        and not requirement.conditions
        and requirement.conflict_group is None
        and requirement.alternative_group is None
        and bool(requirement.evidence)
    )


def _describe_specification(value):
    """Describe the documented limits in their original units."""
    if isinstance(value, RangeValue):
        limits = []
        if value.min is not None:
            label = "at least" if value.min.inclusive else "above"
            limits.append(f"{label} {value.min.value} {value.min.unit}")
        if value.max is not None:
            label = "at most" if value.max.inclusive else "below"
            limits.append(f"{label} {value.max.value} {value.max.unit}")
        return f"Documented limits: {' and '.join(limits)}."

    members = value.values if isinstance(value, SetValue) else (value,)
    descriptions = []
    for item in members:
        description = f"{item.value} {item.unit}"
        if (tolerance := item.tolerance) is not None:
            description += f" (tolerance: -{tolerance.lower} / +{tolerance.upper} {tolerance.unit})"
        descriptions.append(description)
    label = "Documented values" if isinstance(value, SetValue) else "Documented value"
    return f"{label}: {' or '.join(descriptions)}."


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


def _bound(item, quantity, *, lower):
    """Calculate a numerical limit after applying its tolerance and preserve its inclusivity."""
    if item is None:
        return None
    value = _normalize(item, quantity)
    if isinstance(item, NumericBound):
        return value, item.inclusive
    if (tolerance := item.tolerance) is not None:
        amount = tolerance.lower if lower else tolerance.upper
        delta = _deviation(item, amount, tolerance.unit, quantity)
        value = value - delta if lower else value + delta
    return value, True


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
            _bound(value.min, quantity, lower=True),
            _bound(value.max, quantity, lower=False),
        ), low, high)
    members = value.values if isinstance(value, SetValue) else (value,)
    bands = sorted(
        (_bound(item, quantity, lower=True)[0], _bound(item, quantity, lower=False)[0])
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
