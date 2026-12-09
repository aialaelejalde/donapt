"""Define the Pydantic models and structured output schema for technical
specifications extracted by the language model.
"""


import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, FiniteFloat, PositiveInt, StrictInt, model_validator,
)

from backend.technical_extraction.catalogue import (
    CONDITION_PARAMETERS, PARAMETERS, Category,
)

Number = StrictInt | FiniteFloat


def _nonblank(value: str) -> str:
    """Reject blank strings without changing original evidence or units."""
    if not value.strip():
        raise ValueError("Expected nonblank text")
    return value


Nonblank = Annotated[str, AfterValidator(_nonblank)]


class _Record(BaseModel):
    """Use strict types and closed objects throughout the response."""

    model_config = ConfigDict(extra="forbid", strict=True)


class Evidence(_Record):
    """Store an exact quote and its source document and page."""

    document_id: Nonblank
    page: PositiveInt
    quote: Nonblank


class DescriptiveValue(_Record):
    """An equipment description or type, with evidence unless unknown."""

    value: Nonblank
    evidence: list[Evidence]

    @model_validator(mode="after")
    def require_evidence(self) -> Self:
        if self.value != "unknown" and not self.evidence:
            raise ValueError("Confirmed descriptive values require evidence")
        return self


class EquipmentOverview(_Record):
    """The documented device type and brief functional description."""

    type: DescriptiveValue
    description: DescriptiveValue


class DocumentSource(_Record):
    """A cover title or descriptive label linked to a supplied document."""

    document_id: Nonblank
    title: Nonblank
    title_type: Literal["original", "descriptive"]
    evidence: list[Evidence]

    @model_validator(mode="after")
    def require_original_title_evidence(self) -> Self:
        if self.title_type == "original" and not self.evidence:
            raise ValueError("An original title requires evidence")
        return self


class NumericValue(_Record):
    """A number and its documentary unit, or null for a unitless count."""

    value: Number
    unit: Nonblank | None


class NumericBound(NumericValue):
    """One endpoint of a range, with its documented inclusion rule."""

    inclusive: bool


class ChoiceValue(_Record):
    """A documented option from a parameter's permitted choices."""

    type: Literal["choice"]
    value: Nonblank


class UnknownValue(_Record):
    """An applicable essential parameter without sufficient information."""

    type: Literal["unknown"]


class NumericSpecification(NumericValue):
    """One tagged numerical value."""

    type: Literal["numeric"]


class RangeValue(_Record):
    """One-sided or two-sided range; missing bounds are explicit nulls."""

    type: Literal["range"]
    min: NumericBound | None
    max: NumericBound | None

    @model_validator(mode="after")
    def require_bound(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("A range requires at least one bound")
        return self


class SetValue(_Record):
    """Discrete documented values, not a continuous range."""

    type: Literal["set"]
    values: list[NumericValue]

    @model_validator(mode="after")
    def require_values(self) -> Self:
        if not self.values:
            raise ValueError("A set requires at least one value")
        return self


class TextValue(_Record):
    """A concise non-numerical specification."""

    type: Literal["text"]
    value: Nonblank


Value = ChoiceValue | UnknownValue | NumericSpecification | RangeValue | SetValue | TextValue


def numeric_items(value: Value) -> tuple[NumericValue, ...]:
    if isinstance(value, NumericSpecification):
        return (value,)
    if isinstance(value, RangeValue):
        return tuple(bound for bound in (value.min, value.max) if bound is not None)
    if isinstance(value, SetValue):
        return tuple(value.values)
    return ()


class StructuredCondition(_Record):
    """Define a condition using a parameter from the catalogue."""

    type: Literal["structured"]
    parameter: Nonblank
    value: ChoiceValue | NumericSpecification | RangeValue | SetValue

    @model_validator(mode="after")
    def check_parameter(self) -> Self:
        """Validate the parameter and its value against the catalogue."""
        definition = CONDITION_PARAMETERS.get(self.parameter)
        if definition is None or self.value.type not in definition.allowed_types:
            raise ValueError("Unsupported structured condition or value form")
        if isinstance(self.value, ChoiceValue) and self.value.value not in definition.choices:
            raise ValueError("Unsupported structured condition choice")
        if any(item.unit is None for item in numeric_items(self.value)):
            raise ValueError("Numerical conditions require a unit")
        return self


class TextCondition(_Record):
    """A condition that cannot be represented by an approved predicate."""

    type: Literal["text"]
    value: Nonblank


class TechnicalRequirement(_Record):
    """Represent an extracted technical requirement."""

    category: Category
    parameter: Nonblank
    value: Value
    obligation: Literal["required", "recommended", "informative"] | None
    applicability: Literal["applicable", "uncertain"]
    models: list[Nonblank]
    component: Nonblank | None
    subject: Nonblank | None
    conditions: list[StructuredCondition | TextCondition]
    alternative_group: Nonblank | None
    alternative_option: Nonblank | None
    conflict_group: Nonblank | None
    evidence: list[Evidence]

    @model_validator(mode="after")
    def validate_requirement(self) -> Self:
        """Validate the structure and consistency of the requirement."""
        if not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", self.parameter):
            raise ValueError("Expected a descriptive snake_case parameter identifier")

        definition = PARAMETERS.get(self.parameter)
        if definition is not None:
            if self.category != definition.category or self.value.type not in definition.allowed_types:
                raise ValueError("Category or value form does not match the catalogue")
            if isinstance(self.value, ChoiceValue) and self.value.value not in definition.choices:
                raise ValueError("Choice does not match the catalogue")

        if (self.alternative_group is None) != (self.alternative_option is None):
            raise ValueError("Alternative group and option must be supplied together")

        if isinstance(self.value, UnknownValue):
            if definition is None or not definition.essential or self.obligation is not None:
                raise ValueError("Unknown is reserved for essential parameters without an obligation")
            if self.evidence:
                raise ValueError("An unknown requirement cannot contain evidence")
        elif not self.evidence:
            raise ValueError("A documented requirement requires evidence")

        if (definition is None or definition.quantity != "cycles") and any(
            item.unit is None for item in numeric_items(self.value)
        ):
            raise ValueError("Only a documented cycle count may omit its unit")
        return self


class TechnicalExtractionResult(_Record):
    """Represent the technical extraction response from GPT."""

    equipment: EquipmentOverview
    sources: list[DocumentSource]
    requirements: list[TechnicalRequirement]


def structured_output_schema() -> dict:
    """Generate the JSON schema for structured output."""
    return TechnicalExtractionResult.model_json_schema(mode="validation")
