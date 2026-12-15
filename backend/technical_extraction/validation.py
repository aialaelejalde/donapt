"""Validate and consolidate extracted technical specifications, verify their
documentary evidence, preserve requirement relationships, and produce the
validated technical extraction result.
"""


from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cache, lru_cache, partial
import re

from pydantic import ValidationError

from backend.technical_extraction.catalogue import PARAMETERS, Quantity
from backend.technical_extraction.schema import (
    DescriptiveValue, DocumentSource, EquipmentOverview, Evidence,
    NumericSpecification, NumericValue, RangeValue, SetValue,
    TechnicalRequirement, Tolerance, TolerancedValue, Value, numeric_items,
)
from backend.technical_extraction.units import (
    NormalizedMeasurement, is_humidity_point_unit, normalize_measurement, recognize_unit,
)


@dataclass(frozen=True)
class DocumentarySource:
    """Store the original page text and the content sent for extraction."""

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
    retrieval_diagnostics: tuple[str, ...] = ()
    document_urls: tuple[tuple[str, str], ...] = ()


class UnusableExtractionError(ValueError):
    """Raised when all extracted technical requirements fail validation."""

    def __init__(self, diagnostics: Sequence[ValidationDiagnostic]):
        super().__init__("All proposed technical requirements were rejected")
        self.diagnostics = tuple(diagnostics)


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
    reported_conflicts: dict[str, list[dict]] = defaultdict(list)
    check_evidence = partial(_check_evidence, documents=documents, literal=cache(_literal))
    normalize = lru_cache(maxsize=None, typed=True)(normalize_measurement)
    value_key = partial(_value_key, normalize=normalize)
    validated_count = 0
    for index, raw in enumerate(response["requirements"]):
        option = _raw_option(raw)
        if option:
            options[option[0]].add(option[1])
        if isinstance(raw, dict):
            group = raw.get("conflict_group")
            if isinstance(group, str) and group.strip():
                reported_conflicts[group].append(raw)
        requirement = None
        try:
            requirement = TechnicalRequirement.model_validate(raw)
            check_evidence(requirement.evidence)
            definition = PARAMETERS.get(requirement.parameter)
            quantity = definition.quantity if definition else None
            requirement.value = _validate_value(requirement.value, quantity, normalize)
        except (ValueError, ArithmeticError) as error:
            diagnostics.append(ValidationDiagnostic(f"requirements[{index}]", _reason(error), raw))
            if option:
                incomplete.add(option)
            elif (unknown := _unknown_after_rejection(requirement)) is not None:
                accepted.append(unknown)
        else:
            accepted.append(requirement)
            validated_count += 1

    for group, members in options.items():
        if len(members) == 1:
            incomplete.update((group, member) for member in members)

    requirements = _consolidate(
        _validate_conflicts(accepted, reported_conflicts, diagnostics, value_key), value_key,
    )
    requirements = _complete_essentials(requirements)
    for requirement in requirements:
        group, option = requirement.alternative_group, requirement.alternative_option
        if group is not None and option is not None and (
            requirement.applicability == "uncertain" or requirement.value == "unknown"
        ):
            incomplete.add((group, option))
    equipment = EquipmentOverview(
        type=_validate_description(response["equipment"]["type"], "equipment.type", check_evidence, diagnostics),
        description=_validate_description(
            response["equipment"]["description"], "equipment.description", check_evidence, diagnostics,
        ),
    )
    sources = _validate_sources(response["sources"], documents, model, diagnostics, check_evidence)
    if response["requirements"] and not validated_count:
        raise UnusableExtractionError(diagnostics)
    return ValidatedExtraction(equipment, sources, tuple(requirements), frozenset(incomplete), tuple(diagnostics))


def _reason(error: ValueError | ArithmeticError) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, entry['loc'])) or 'record'}: {entry['msg']}"
            for entry in error.errors(include_url=False, include_context=False, include_input=False)
        )
    return str(error)


def _unknown_after_rejection(requirement: TechnicalRequirement | None) -> TechnicalRequirement | None:
    """Keep the known scope of a rejected essential requirement."""
    if requirement is None or requirement.applicability != "applicable" or requirement.parameter not in PARAMETERS:
        return None
    return requirement.model_copy(update={
        "value": "unknown", "obligation": None, "conflict_group": None, "evidence": [],
    })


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
    *, literal: Callable[[str], str],
) -> tuple[str, ...]:
    for item in evidence:
        document = documents.get(item.document_id)
        where = f"{item.document_id}, page {item.page}"
        if document is None:
            raise ValueError(f"Unknown or ineligible evidence document: {item.document_id}")
        original = document.original_text.get(item.page)
        if original is None:
            raise ValueError(f"Evidence page does not exist: {where}")
        quote = literal(item.quote)
        if not quote or quote not in literal(original):
            raise ValueError(f"Quote is not literal in the original text: {where}")
        if not any(quote in literal(fragment) for fragment in document.supplied_text.get(item.page, ())):
            raise ValueError(f"Quote was not supplied in a single original fragment: {where}")
    return tuple(item.quote for item in evidence)


def _current_form(unit: str) -> str:
    form = re.fullmatch(r"(?:v|volts?)\s*(ac|dc)", unit.casefold().strip())
    return form[1].upper() if form else ""


def _validate_value(value: Value, quantity: Quantity | None, normalize: Callable[..., NormalizedMeasurement]) -> Value:
    """Check numerical consistency and normalize inclusive point ranges."""
    items = numeric_items(value)
    if not items:
        return value
    normalized = [normalize(item.value, item.unit, quantity=quantity) for item in items]
    if len({(item.quantity, item.unit) for item in normalized}) != 1:
        raise ValueError("Numerical values use incompatible dimensions or units")
    for item, measurement in zip(items, normalized, strict=True):
        tolerance = value.tolerance if isinstance(value, RangeValue) else (
            item.tolerance if isinstance(item, TolerancedValue) else None
        )
        _check_tolerance(tolerance, measurement, normalize)
    if isinstance(value, RangeValue) and value.min is not None and value.max is not None:
        lower, upper = normalized
        current_types = {_current_form(item.unit) for item in items}
        if current_types == {"AC", "DC"}:
            raise ValueError("Range bounds specify incompatible AC and DC units")
        if lower.value > upper.value:
            raise ValueError("Range minimum exceeds maximum after conversion")
        if lower == upper and not (value.min.inclusive and value.max.inclusive):
            raise ValueError("Range with equal bounds excludes its only value")
        if (lower == upper and value.min.inclusive and value.max.inclusive
                and len(current_types) == 1):
            return NumericSpecification(type="numeric", value=value.min.value, unit=value.min.unit,
                                        tolerance=value.tolerance)
    if isinstance(value, SetValue) and len(value.values) == 1:
        member = value.values[0]
        return NumericSpecification(type="numeric", value=member.value, unit=member.unit,
                                    tolerance=member.tolerance)
    return value


def _check_tolerance(
    tolerance: Tolerance | None, measurement: NormalizedMeasurement,
    normalize: Callable[..., NormalizedMeasurement],
) -> None:
    if tolerance is None:
        return
    if is_humidity_point_unit(tolerance.unit):
        if measurement.quantity != "relative_humidity":
            raise ValueError("Humidity-point tolerance requires a humidity measurement")
    elif recognize_unit(tolerance.unit) != "%":
        deviation = normalize(
            tolerance.lower, tolerance.unit, quantity=measurement.quantity, deviation=True,
        )
        if deviation.unit != measurement.unit:
            raise ValueError("Tolerance uses an incompatible absolute unit")


def _validate_description(
    raw: object, location: str, check_evidence: Callable[[Sequence[Evidence]], tuple[str, ...]],
    diagnostics: list[ValidationDiagnostic],
) -> DescriptiveValue:
    try:
        fact = DescriptiveValue.model_validate(raw)
        if fact.value == "unknown" and fact.evidence:
            raise ValueError("An unknown descriptive value cannot contain evidence")
        check_evidence(fact.evidence)
    except ValueError as error:
        diagnostics.append(ValidationDiagnostic(location, _reason(error), raw))
        return DescriptiveValue(value="unknown", evidence=[])
    return fact


def _title_words(text: str) -> str:
    """Ignore title formatting, but not changed, translated or invented words."""
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _contains_words(text: str, words: str) -> bool:
    return bool(words) and f" {words} " in f" {text} "


def _title_supported(title: str, quotes: Sequence[str]) -> bool:
    words = _title_words(title)
    if not words:
        return False
    def unspace(match: re.Match[str]) -> str:
        letters = "".join(match[0].casefold().split())
        part = re.search(r"(?<!\w)" + " *".join(map(re.escape, letters)) + r"(?!\w)", words)
        return part[0] if part else match[0]

    phrases = tuple(dict.fromkeys(filter(None, (
        _title_words(re.sub(r"(?<!\w)(?:[^\W\d_][^\S\r\n]+){2,}[^\W\d_](?!\w)", unspace, quote))
        for quote in quotes
    ))))
    if any(_contains_words(phrase, words) for phrase in phrases):
        return True

    tokens = words.split()

    @cache
    def matches(start: int) -> list[tuple[int, str]]:
        candidates = []
        for end in range(len(tokens), start, -1):
            part = " ".join(tokens[start:end])
            for phrase in phrases:
                if part == phrase or (end > start + 1 and _contains_words(phrase, part)):
                    candidates.append((end, phrase))
        return candidates

    @cache
    def cover(start: int, unused: frozenset[str]) -> bool:
        if start == len(tokens):
            return True
        return any(phrase in unused and cover(end, unused - {phrase}) for end, phrase in matches(start))

    return cover(0, frozenset(phrases))


def _validate_sources(
    records: Sequence[object], documents: Mapping[str, DocumentarySource], model: str,
    diagnostics: list[ValidationDiagnostic],
    check_evidence: Callable[[Sequence[Evidence]], tuple[str, ...]],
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
            quotes = check_evidence(source.evidence)
            if source.title_type == "original":
                if any(item.page != 1 for item in source.evidence):
                    raise ValueError("Original titles require cover evidence")
                if not _title_supported(source.title, quotes):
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


def _value_key(value: Value, quantity: Quantity | None, *, normalize: Callable[..., NormalizedMeasurement]) -> tuple:
    """Represent values in a common format for comparison."""
    def measurement(item: NumericValue) -> tuple[NormalizedMeasurement, str]:
        return normalize(item.value, item.unit, quantity=quantity), _current_form(item.unit)

    def tolerance_key(tolerance: Tolerance | None) -> tuple | None:
        if tolerance is None:
            return None
        if is_humidity_point_unit(tolerance.unit):
            return "humidity_points", Decimal(str(tolerance.lower)), Decimal(str(tolerance.upper))
        if recognize_unit(tolerance.unit) == "%":
            return "percent", Decimal(str(tolerance.lower)), Decimal(str(tolerance.upper))
        return tuple(
            normalize(amount, tolerance.unit, quantity=quantity, deviation=True)
            for amount in (tolerance.lower, tolerance.upper)
        )

    if isinstance(value, NumericSpecification):
        return value.type, measurement(value), tolerance_key(value.tolerance)
    if isinstance(value, RangeValue):
        return value.type, tolerance_key(value.tolerance), *(
            (measurement(item), item.inclusive) if item else None for item in (value.min, value.max)
        )
    if isinstance(value, SetValue):
        return value.type, frozenset((measurement(item), tolerance_key(item.tolerance)) for item in value.values)
    if value == "unknown":
        return ("unknown",)
    return "string", _literal(value)


def _scope_key(requirement: TechnicalRequirement) -> tuple:
    """Identify requirements with the same scope of applicability."""
    return requirement.category, requirement.parameter, *_applicability_scope(requirement)


def _applicability_scope(requirement: TechnicalRequirement) -> tuple:
    """Compare where requirements apply independently of their parameters."""
    return (
        requirement.applicability,
        frozenset(_literal(model) for model in requirement.models),
        _literal(requirement.subject or ""), frozenset(map(_literal, requirement.conditions)),
        requirement.alternative_group, requirement.alternative_option,
    )


def _consolidate(
    requirements: Sequence[TechnicalRequirement],
    value_key: Callable[[Value, Quantity | None], tuple],
) -> list[TechnicalRequirement]:
    """Merge equivalent requirements and their evidence."""
    equivalent: dict[tuple, TechnicalRequirement] = {}
    supported = {
        _scope_key(item) for item in requirements if item.value != "unknown"
    }
    for item in requirements:
        scope = _scope_key(item)
        if item.value == "unknown" and scope in supported:
            continue
        definition = PARAMETERS.get(item.parameter)
        key = (scope, item.obligation, item.conflict_group,
               value_key(item.value, definition.quantity if definition else None))
        previous = equivalent.get(key, item)
        seen = set()
        evidence = []
        for quote in (*previous.evidence, *item.evidence):
            reference = quote.document_id, quote.page, _literal(quote.quote)
            if reference not in seen:
                seen.add(reference)
                evidence.append(quote)
        equivalent[key] = previous.model_copy(update={"evidence": evidence})
    return list(equivalent.values())


def _validate_conflicts(
    requirements: list[TechnicalRequirement], reported: Mapping[str, Sequence[dict]],
    diagnostics: list[ValidationDiagnostic],
    value_key: Callable[[Value, Quantity | None], tuple],
) -> list[TechnicalRequirement]:
    """Check conflict groups and remove those without distinct, comparable requirements."""
    scopes: dict[str, set[tuple]] = defaultdict(set)
    values: dict[str, set[tuple]] = defaultdict(set)
    for item in requirements:
        group = item.conflict_group
        if group is not None and item.value != "unknown":
            definition = PARAMETERS.get(item.parameter)
            scopes[group].add(_scope_key(item))
            values[group].add(value_key(item.value, definition.quantity if definition else None))

    invalid = {group for group in reported if len(scopes[group]) != 1 or len(values[group]) < 2}
    for group in sorted(invalid):
        diagnostics.append(ValidationDiagnostic(
            "conflict_group", "A reported group lacks distinct validated members in a comparable scope",
            {"group": group, "members": reported[group]},
        ))
    return [
        item.model_copy(update={"conflict_group": None})
        if item.conflict_group is not None and (item.conflict_group in invalid or item.value == "unknown")
        else item
        for item in requirements
    ]


def _irrelevant_electrical_parameters(
    requirements: Sequence[TechnicalRequirement], main_scope: tuple,
) -> dict[tuple, set[str]]:
    """Find electrical fields that do not apply in each confirmed scope."""
    choices: dict[tuple, set[tuple[str, str]]] = defaultdict(set)
    applicable_choices: dict[tuple, set[tuple[str, str]]] = defaultdict(set)
    for item in requirements:
        if (item.parameter not in {"electricity_required", "current_type"}
                or item.applicability != "applicable" or not isinstance(item.value, str)):
            continue
        scope = _applicability_scope(item)
        choice = item.parameter, item.value
        applicable_choices[scope].add(choice)
        if item.conflict_group is None:
            choices[scope].add(choice)

    all_choices = set().union(*applicable_choices.values())
    irrelevant = {}
    for scope, confirmed in choices.items():
        competing = all_choices if scope == main_scope else applicable_choices[scope] | applicable_choices[main_scope]
        if ("electricity_required", "no") in confirmed and ("electricity_required", "yes") not in competing:
            irrelevant[scope] = {"voltage", "frequency", "current_type"}
        elif ("current_type", "DC") in confirmed and not competing & {("current_type", "AC"), ("current_type", "both")}:
            irrelevant[scope] = {"frequency"}
    return irrelevant


def _complete_essentials(requirements: list[TechnicalRequirement]) -> list[TechnicalRequirement]:
    """Keep omissions unknown, except for explicitly irrelevant electrical fields."""
    main_scope = ("applicable", frozenset(), "", frozenset(), None, None)
    irrelevant = _irrelevant_electrical_parameters(requirements, main_scope)

    result = [
        item for item in requirements
        if not (item.value == "unknown" and item.parameter in irrelevant.get(_applicability_scope(item), ()))
    ]
    present = {
        item.parameter for item in result
        if item.applicability == "applicable" or item.value == "unknown"
    }
    for parameter, definition in PARAMETERS.items():
        if parameter not in present and parameter not in irrelevant.get(main_scope, ()):
            result.append(TechnicalRequirement(
                category=definition.category, parameter=parameter, value="unknown",
                obligation=None, applicability="applicable", models=[], subject=None,
                conditions=[], alternative_group=None, alternative_option=None, conflict_group=None, evidence=[],
            ))
    return result
