"""Validate and consolidate extracted technical specifications, verify their
documentary evidence, preserve requirement relationships, and produce the
validated technical extraction result.
"""


from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
import re

from pydantic import ValidationError

from backend.technical_extraction.catalogue import CONDITION_PARAMETERS, PARAMETERS, Quantity
from backend.technical_extraction.schema import (
    ChoiceValue, DescriptiveValue, DocumentSource, EquipmentOverview, Evidence, NumericBound,
    NumericSpecification, NumericValue, RangeValue, SetValue, StructuredCondition,
    TechnicalRequirement, TextCondition, UnknownValue, Value, numeric_items,
)
from backend.technical_extraction.units import NormalizedMeasurement, normalize_measurement, recognize_unit


@dataclass(frozen=True)
class DocumentarySource:
    """Store the original PDF text and the text fragments sent to GPT.

    Page numbers start at 1. Supplied fragments are kept separate
    and exclude supplementary table representations.
    """

    original_text: Mapping[int, str]
    supplied_text: Mapping[int, Sequence[str]]


@dataclass(frozen=True)
class ValidationDiagnostic:
    """Record an issue detected during validation."""

    location: str
    reason: str
    record: object


@dataclass(frozen=True)
class ValidatedExtraction:
    """Store the results of technical extraction after validation."""

    equipment: EquipmentOverview
    sources: tuple[DocumentSource, ...]
    requirements: tuple[TechnicalRequirement, ...]
    incomplete_options: frozenset[tuple[str, str]]
    diagnostics: tuple[ValidationDiagnostic, ...]


def validate_extraction(
    response: object,
    documents: Mapping[str, DocumentarySource],
    *,
    model: str,
) -> ValidatedExtraction:
    """Validate extracted information against the source documents.

    Reject invalid response structures and record individual validation
    errors without discarding valid records.
    """
    if (
        not isinstance(response, dict)
        or response.keys() != {"equipment", "sources", "requirements"}
        or not isinstance(response["equipment"], dict)
        or response["equipment"].keys() != {"type", "description"}
        or not isinstance(response["sources"], list)
        or not isinstance(response["requirements"], list)
    ):
        raise ValueError("Invalid technical extraction response envelope")

    diagnostics: list[ValidationDiagnostic] = []
    accepted: list[TechnicalRequirement] = []
    incomplete: set[tuple[str, str]] = set()
    options: dict[str, set[str]] = defaultdict(set)
    reported_conflicts: set[str] = set()
    for index, raw in enumerate(response["requirements"]):
        option = _raw_option(raw)
        if option:
            options[option[0]].add(option[1])
        if isinstance(raw, dict):
            group = raw.get("conflict_group")
            if isinstance(group, str) and group.strip():
                reported_conflicts.add(group)
        requirement = None
        scope_checked = False
        try:
            requirement = TechnicalRequirement.model_validate(raw)
            numerical_conditions = [
                condition for condition in requirement.conditions if isinstance(condition, StructuredCondition)
            ]
            scope_checked = not numerical_conditions
            quotes = _check_evidence(requirement.evidence, documents)
            for condition in numerical_conditions:
                _check_value(condition.value, CONDITION_PARAMETERS[condition.parameter].quantity, quotes)
            scope_checked = True
            definition = PARAMETERS.get(requirement.parameter)
            _check_value(requirement.value, definition.quantity if definition else None, quotes)
        except (ValueError, ArithmeticError) as error:
            diagnostics.append(ValidationDiagnostic(f"requirements[{index}]", _reason(error), raw))
            if option:
                incomplete.add(option)
            elif scope_checked and requirement is not None and requirement.applicability == "applicable":
                definition = PARAMETERS.get(requirement.parameter)
                if definition and definition.essential:
                    accepted.append(requirement.model_copy(update={
                        "value": UnknownValue(type="unknown"), "obligation": None,
                        "conflict_group": None, "evidence": [],
                    }))
        else:
            accepted.append(requirement)
            if option and (
                requirement.applicability == "uncertain" or isinstance(requirement.value, UnknownValue)
            ):
                incomplete.add(option)

    for group, members in options.items():
        if len(members) == 1:
            incomplete.update((group, member) for member in members)

    requirements, memberships = _consolidate(accepted)
    requirements = _mark_conflicts(requirements, memberships, reported_conflicts, diagnostics)
    requirements = _complete_essentials(requirements)
    equipment = EquipmentOverview(
        type=_validate_description(response["equipment"]["type"], "equipment.type", documents, diagnostics),
        description=_validate_description(
            response["equipment"]["description"], "equipment.description", documents, diagnostics,
        ),
    )
    sources = _validate_sources(response["sources"], documents, model, diagnostics)
    return ValidatedExtraction(equipment, sources, tuple(requirements), frozenset(incomplete), tuple(diagnostics))


def _reason(error: ValueError | ArithmeticError) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, entry['loc'])) or 'record'}: {entry['msg']}"
            for entry in error.errors(include_url=False, include_context=False, include_input=False)
        )
    return str(error)


def _raw_option(raw: object) -> tuple[str, str] | None:
    if isinstance(raw, dict):
        group, option = raw.get("alternative_group"), raw.get("alternative_option")
        if isinstance(group, str) and group.strip() and isinstance(option, str) and option.strip():
            return group, option
    return None


def _literal(text: str) -> str:
    """Relax only spaces, tabs and line wrapping for quotation matching."""
    return re.sub(r"[ \t\r\n]+", " ", text).strip(" ")


def _check_evidence(
    evidence: Sequence[Evidence], documents: Mapping[str, DocumentarySource],
) -> tuple[str, ...]:
    for item in evidence:
        document = documents.get(item.document_id)
        where = f"{item.document_id}, page {item.page}"
        if document is None:
            raise ValueError(f"Unknown or ineligible evidence document: {item.document_id}")
        original = document.original_text.get(item.page)
        if original is None:
            raise ValueError(f"Evidence page does not exist: {where}")
        quote = _literal(item.quote)
        if not quote or quote not in _literal(original):
            raise ValueError(f"Quote is not literal in the original text: {where}")
        if not any(quote in _literal(fragment) for fragment in document.supplied_text.get(item.page, ())):
            raise ValueError(f"Quote was not supplied in a single original fragment: {where}")
    return tuple(item.quote for item in evidence)


# Match complete numbers without splitting decimal or thousands separators.
_NUMBER = re.compile(r"(?<![\w.,])[+\-−]?\d+(?:[ \u00a0\u202f]\d{3}(?!\d))*(?:[.,]\d+)*(?![\d]|[.,]\d)")
_UNIT_TOKEN = re.compile(r"[ \t]*[%°A-Za-z][%°A-Za-z³3]*(?:[ \t]*/[ \t]*[A-Za-z]+)?")
_BOUND = re.compile(
    r"(?:<=|>=|[<>≤≥]|\b(?:less than(?: or equal to)?|greater than(?: or equal to)?|"
    r"below|above|up to|at most|at least|no more than|no less than|"
    r"maximum(?: of)?|minimum(?: of)?))\s*$", re.IGNORECASE,
)
_EXCLUSIVE = {"<", ">", "less than", "greater than", "below", "above"}
_LOWER = {
    ">", ">=", "≥", "greater than", "greater than or equal to",
    "above", "at least", "no less than", "minimum", "minimum of",
}


def _source_number(raw: str) -> Decimal | None:
    """Parse only notation with one defensible numerical interpretation."""
    raw = raw.replace("−", "-")
    if " " in raw or "\u00a0" in raw or "\u202f" in raw:
        if raw.count(",") + raw.count(".") > 1:
            return None
        return Decimal(re.sub(r"[ \u00a0\u202f]", "", raw).replace(",", "."))
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        grouping = "." if decimal == "," else ","
        integer, fraction = raw.rsplit(decimal, 1)
        if not re.fullmatch(rf"[+-]?\d{{1,3}}(?:{re.escape(grouping)}\d{{3}})+", integer):
            return None
        return Decimal(integer.replace(grouping, "") + "." + fraction)
    separator = "," if "," in raw else "."
    if raw.count(separator) > 1:
        if not re.fullmatch(rf"[+-]?\d{{1,3}}(?:{re.escape(separator)}\d{{3}})+", raw):
            return None
        return Decimal(raw.replace(separator, ""))
    if separator in raw:
        integer, fraction = raw.split(separator)
        if 1 <= len(integer.lstrip("+-")) <= 3 and int(integer) != 0 and len(fraction) == 3:
            return None  # It could be a decimal or a thousands separator.
    return Decimal(raw.replace(",", "."))


def _current_form(unit: str) -> str:
    return {"vac": "AC", "vdc": "DC"}.get("".join(unit.casefold().split()), "")


def _read_unit(text: str, offset: int) -> tuple[str, str] | None:
    """Identify the unit immediately following a numerical value."""
    result = None
    end = offset
    for _ in range(3):
        part = _UNIT_TOKEN.match(text, end)
        if part is None:
            break
        end = part.end()
        raw = text[offset:end].strip()
        try:
            unit = recognize_unit(raw)
        except ValueError:
            continue
        if not re.match(r"[\w°%/]|\s*\(\s*(?:g|a|gauge|absolute)\s*\)", text[end:], re.IGNORECASE):
            result = unit, _current_form(raw)
    return result


def _source_measurements(quote: str, kind: str) -> list[tuple[Decimal, tuple[str, str] | None, str]]:
    """Extract numerical values and their associated units from a quote."""
    matches = list(_NUMBER.finditer(quote))
    measures = []
    trailing_unit = None
    for index in reversed(range(len(matches))):
        match = matches[index]
        unit = _read_unit(quote, match.end())
        if unit is None and trailing_unit is not None and index + 1 < len(matches):
            connector = quote[match.end():matches[index + 1].start()].strip()
            if (
                (kind == "range" and connector.casefold() in {"-", "–", "—", "to"})
                or (kind == "set" and connector.casefold() in {"/", ",", ";", "or", "and"})
            ):
                unit = trailing_unit
        trailing_unit = unit
        number = _source_number(match.group())
        if number is not None:
            cue = _BOUND.search(quote[:match.start()])
            measures.append((number, unit, _literal(cue.group()).casefold() if cue else ""))
    return measures


def _check_value(value: Value, quantity: Quantity | None, quotes: Sequence[str]) -> None:
    items = numeric_items(value)
    if not items:
        return
    normalized = [normalize_measurement(item.value, item.unit, quantity=quantity) for item in items]
    if len({(item.quantity, item.unit) for item in normalized}) != 1:
        raise ValueError("Numerical values use incompatible dimensions or units")
    if isinstance(value, RangeValue) and len(normalized) == 2 and normalized[0].value > normalized[1].value:
        raise ValueError("Range minimum exceeds maximum after conversion")

    measurements = [item for quote in quotes for item in _source_measurements(quote, value.type)]
    for item in items:
        source_unit = recognize_unit(item.unit, quantity=quantity)
        current = _current_form(item.unit or "")
        if not any(
            number == Decimal(str(item.value))
            and (
                (unit is None and item.unit is None)
                or (unit is not None and unit[0] == source_unit and (not current or current == unit[1]))
            )
            and (
                not isinstance(item, NumericBound) or not cue
                or ((cue not in _EXCLUSIVE) == item.inclusive and (cue in _LOWER) == (item is value.min))
            )
            for number, unit, cue in measurements
        ):
            raise ValueError(f"Evidence does not support the stated value and unit: {item.value} {item.unit or ''}".rstrip())


def _validate_description(
    raw: object, location: str, documents: Mapping[str, DocumentarySource],
    diagnostics: list[ValidationDiagnostic],
) -> DescriptiveValue:
    try:
        fact = DescriptiveValue.model_validate(raw)
        if fact.value == "unknown" and fact.evidence:
            raise ValueError("An unknown descriptive value cannot contain evidence")
        _check_evidence(fact.evidence, documents)
    except ValueError as error:
        diagnostics.append(ValidationDiagnostic(location, _reason(error), raw))
        return DescriptiveValue(value="unknown", evidence=[])
    return fact


def _title_words(text: str) -> str:
    """Ignore title formatting, but not changed, translated or invented words."""
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _contains_words(text: str, words: str) -> bool:
    return bool(words) and f" {words} " in f" {text} "


def _validate_sources(
    records: Sequence[object], documents: Mapping[str, DocumentarySource], model: str,
    diagnostics: list[ValidationDiagnostic],
) -> tuple[DocumentSource, ...]:
    valid: dict[str, DocumentSource] = {}
    fallback = f"{model} — Document"
    for index, raw in enumerate(records):
        try:
            source = DocumentSource.model_validate(raw)
            if source.document_id not in documents:
                raise ValueError("Unknown or ineligible title document")
            if any(item.document_id != source.document_id for item in source.evidence):
                raise ValueError("Title evidence belongs to another document")
            quotes = _check_evidence(source.evidence, documents)
            if source.title_type == "original":
                if any(item.page != 1 for item in source.evidence):
                    raise ValueError("Original titles require cover evidence")
                if not _contains_words(_title_words(" ".join(quotes)), _title_words(source.title)):
                    raise ValueError("Original title is not supported by the cover quotations")
            elif source.title not in {model, fallback}:
                prefix = f"{model} — "
                kind = _title_words(source.title.removeprefix(prefix))
                if not source.title.startswith(prefix) or not any(
                    _contains_words(_title_words(quote), kind) for quote in quotes
                ):
                    raise ValueError("Descriptive document type is not supported")
            previous = valid.get(source.document_id)
            if previous is not None and previous != source:
                raise ValueError("Duplicate document title record")
            valid[source.document_id] = source
        except ValueError as error:
            diagnostics.append(ValidationDiagnostic(f"sources[{index}]", _reason(error), raw))
    return tuple(
        valid.get(identifier) or DocumentSource(
            document_id=identifier, title=fallback, title_type="descriptive", evidence=[],
        )
        for identifier in documents
    )


def _value_key(value: Value, quantity: Quantity | None) -> tuple:
    """Represent values in a common format for comparison."""
    def measurement(item: NumericValue) -> tuple[NormalizedMeasurement, str]:
        return normalize_measurement(item.value, item.unit, quantity=quantity), _current_form(item.unit or "")

    if isinstance(value, NumericSpecification):
        return value.type, measurement(value)
    if isinstance(value, RangeValue):
        return value.type, *(
            (measurement(item), item.inclusive) if item else None for item in (value.min, value.max)
        )
    if isinstance(value, SetValue):
        return value.type, frozenset(measurement(item) for item in value.values)
    if isinstance(value, UnknownValue):
        return (value.type,)
    return value.type, _literal(value.value)


def _scope_key(requirement: TechnicalRequirement) -> tuple:
    """Identify requirements with the same scope of applicability."""
    conditions = frozenset(
        (condition.type, _literal(condition.value)) if isinstance(condition, TextCondition) else
        (condition.type, condition.parameter, _value_key(
            condition.value, CONDITION_PARAMETERS[condition.parameter].quantity,
        ))
        for condition in requirement.conditions
    )
    return (
        requirement.category, requirement.parameter, requirement.applicability,
        frozenset(_literal(model) for model in requirement.models),
        _literal(requirement.component or ""), _literal(requirement.subject or ""), conditions,
        requirement.alternative_group, requirement.alternative_option,
    )


def _consolidate(
    requirements: Sequence[TechnicalRequirement],
) -> tuple[list[TechnicalRequirement], list[set[str]]]:
    """Merge equivalent requirements and their evidence."""
    equivalent: dict[tuple, TechnicalRequirement] = {}
    memberships: dict[tuple, set[str]] = defaultdict(set)
    supported = {
        _scope_key(item) for item in requirements if not isinstance(item.value, UnknownValue)
    }
    for item in requirements:
        scope = _scope_key(item)
        if isinstance(item.value, UnknownValue) and scope in supported:
            continue
        definition = PARAMETERS.get(item.parameter)
        key = scope, item.obligation, _value_key(item.value, definition.quantity if definition else None)
        previous = equivalent.get(key, item)
        seen = set()
        evidence = []
        for quote in (*previous.evidence, *item.evidence):
            reference = quote.document_id, quote.page, _literal(quote.quote)
            if reference not in seen:
                seen.add(reference)
                evidence.append(quote)
        equivalent[key] = previous.model_copy(update={"evidence": evidence})
        if item.conflict_group is not None:
            memberships[key].add(item.conflict_group)
    return list(equivalent.values()), [memberships[key] for key in equivalent]


def _comparable_shape(item: TechnicalRequirement) -> tuple | None:
    """Identify the characteristics needed to compare numerical requirements."""
    values = numeric_items(item.value)
    if not values:
        return None
    definition = PARAMETERS.get(item.parameter)
    reference = normalize_measurement(values[0].value, values[0].unit,
                                      quantity=definition.quantity if definition else None)
    return (
        item.value.type, reference.quantity, reference.unit,
        frozenset(_current_form(value.unit or "") for value in values),
        None if not isinstance(item.value, RangeValue) else (item.value.min is not None, item.value.max is not None),
    )


def _mark_conflicts(
    requirements: list[TechnicalRequirement], memberships: list[set[str]], reported: set[str],
    diagnostics: list[ValidationDiagnostic],
) -> list[TechnicalRequirement]:
    scopes: dict[tuple, list[int]] = defaultdict(list)
    for index, item in enumerate(requirements):
        if not isinstance(item.value, UnknownValue):
            scopes[_scope_key(item)].append(index)

    active: dict[int, str] = {}
    allocated: set[str] = set()
    retained: set[str] = set()
    incomplete: set[str] = set()
    counter = 0

    def assign(indices: set[int], labels: set[str]) -> None:
        nonlocal counter
        preferred = min(labels - allocated, default=None)
        if preferred is None:
            while True:
                counter += 1
                preferred = f"C{counter}"
                if preferred not in reported and preferred not in allocated:
                    break
        allocated.add(preferred)
        active.update(dict.fromkeys(indices, preferred))

    def record_key(index: int) -> str:
        return requirements[index].model_dump_json(exclude={"evidence", "conflict_group"})

    for indices in sorted(scopes.values(), key=lambda members: min(map(record_key, members))):
        explicit: dict[str, list[int]] = defaultdict(list)
        numeric: dict[tuple, list[int]] = defaultdict(list)
        for index in indices:
            item = requirements[index]
            for group in memberships[index]:
                explicit[group].append(index)
            shape = _comparable_shape(item)
            if shape is not None and item.applicability == "applicable" and item.obligation is not None:
                numeric[item.obligation, shape].append(index)
        links: list[tuple[set[int], set[str]]] = []
        for group, members in explicit.items():
            definition = PARAMETERS.get(requirements[members[0]].parameter)
            quantity = definition.quantity if definition else None
            if len({_value_key(requirements[index].value, quantity) for index in members}) > 1:
                links.append((set(members), {group}))
                retained.add(group)
            else:
                incomplete.add(group)
        for members in numeric.values():
            if len(members) > 1:
                links.append((set(members), set()))

        groups: list[tuple[set[int], set[str]]] = []
        for members, labels in links:
            separate = []
            for existing, existing_labels in groups:
                if members & existing:
                    members.update(existing)
                    labels.update(existing_labels)
                else:
                    separate.append((existing, existing_labels))
            groups = [*separate, (members, labels)]
        for members, labels in sorted(groups, key=lambda group: min(map(record_key, group[0]))):
            assign(members, labels)

    for group in sorted((reported - retained) | incomplete):
        diagnostics.append(ValidationDiagnostic(
            "conflict_group", "A reported group lacks distinct validated members in a comparable scope", group,
        ))
    return [
        item if item.conflict_group == active.get(index)
        else item.model_copy(update={"conflict_group": active.get(index)})
        for index, item in enumerate(requirements)
    ]


def _complete_essentials(requirements: list[TechnicalRequirement]) -> list[TechnicalRequirement]:
    """Keep omissions unknown, except for explicitly irrelevant electrical fields."""
    choices = {
        (item.parameter, item.value.value)
        for item in requirements
        if isinstance(item.value, ChoiceValue) and item.applicability == "applicable"
        and not (item.models or item.component or item.subject or item.conditions
                 or item.alternative_group or item.conflict_group)
    }
    applicable_choices = {
        (item.parameter, item.value.value)
        for item in requirements
        if isinstance(item.value, ChoiceValue) and item.applicability == "applicable"
    }
    irrelevant: set[str] = set()
    if ("electricity_required", "no") in choices and ("electricity_required", "yes") not in applicable_choices:
        irrelevant.update(("voltage", "frequency", "current_type"))
    elif ("current_type", "DC") in choices and not applicable_choices & {
        ("current_type", "AC"), ("current_type", "both"),
    }:
        irrelevant.add("frequency")

    result = [
        item for item in requirements
        if not (item.parameter in irrelevant and isinstance(item.value, UnknownValue))
    ]
    present = {item.parameter for item in result if item.applicability == "applicable"}
    for parameter, definition in PARAMETERS.items():
        if definition.essential and parameter not in present and parameter not in irrelevant:
            result.append(TechnicalRequirement(
                category=definition.category, parameter=parameter, value=UnknownValue(type="unknown"),
                obligation=None, applicability="applicable", models=[], component=None, subject=None,
                conditions=[], alternative_group=None, alternative_option=None, conflict_group=None, evidence=[],
            ))
    return result
