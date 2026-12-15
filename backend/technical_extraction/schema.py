"""Define the Pydantic models and structured output schema for technical
specifications extracted by the language model.
"""


from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, FiniteFloat, PositiveInt, StrictInt, model_validator,
)

from backend.technical_extraction.catalogue import PARAMETERS, Category

Number = StrictInt | FiniteFloat
NonnegativeNumber = Annotated[StrictInt, Field(ge=0)] | Annotated[FiniteFloat, Field(ge=0)]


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
    """A number and its original documentary unit."""

    value: Number
    unit: Nonblank


class NumericBound(NumericValue):
    """One endpoint of a range, with its documented inclusion rule."""

    inclusive: bool


class Tolerance(_Record):
    """Store the allowed variation of a value in its original unit."""

    lower: NonnegativeNumber
    upper: NonnegativeNumber
    unit: Nonblank


class TolerancedValue(NumericValue):
    """A documented number with an optional individual tolerance."""

    tolerance: Tolerance | None = None


class NumericSpecification(TolerancedValue):
    """One tagged numerical value."""

    type: Literal["numeric"]


class RangeValue(_Record):
    """One-sided or two-sided range; missing bounds are explicit nulls."""

    type: Literal["range"]
    min: NumericBound | None
    max: NumericBound | None
    tolerance: Tolerance | None = None

    @model_validator(mode="after")
    def require_bound(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("A range requires at least one bound")
        return self


class SetValue(_Record):
    """Discrete documented values, not a continuous range."""

    type: Literal["set"]
    values: list[TolerancedValue]

    @model_validator(mode="after")
    def require_values(self) -> Self:
        if not self.values:
            raise ValueError("A set requires at least one value")
        return self


Value = Nonblank | NumericSpecification | RangeValue | SetValue


def numeric_items(value: Value) -> tuple[NumericValue, ...]:
    if isinstance(value, NumericSpecification):
        return (value,)
    if isinstance(value, RangeValue):
        return tuple(bound for bound in (value.min, value.max) if bound is not None)
    if isinstance(value, SetValue):
        return tuple(value.values)
    return ()


class TechnicalRequirement(_Record):
    """Represent an extracted technical requirement."""

    category: Category
    parameter: Nonblank
    value: Value
    obligation: Literal["required", "recommended", "informative"] | None
    applicability: Literal["applicable", "uncertain"]
    models: list[Nonblank]
    subject: Nonblank | None
    conditions: list[Nonblank]
    alternative_group: Nonblank | None
    alternative_option: Nonblank | None
    conflict_group: Nonblank | None
    evidence: list[Evidence]

    @model_validator(mode="after")
    def validate_requirement(self) -> Self:
        """Validate the structure and consistency of the requirement."""
        definition = PARAMETERS.get(self.parameter)
        if definition is not None and self.category != definition.category:
            raise ValueError("Category does not match the essential parameter")

        if self.value != "unknown":
            if isinstance(self.value, str):
                if definition is not None and (
                    definition.quantity is not None or (definition.choices and self.value not in definition.choices)
                ):
                    raise ValueError("String value does not match the essential parameter")
            elif definition is None or definition.quantity is None:
                raise ValueError("Structured numerical values require an essential numerical parameter")

        if (self.alternative_group is None) != (self.alternative_option is None):
            raise ValueError("Alternative group and option must be supplied together")

        if self.value == "unknown":
            if definition is None or self.obligation is not None:
                raise ValueError("Unknown is reserved for essential parameters without an obligation")
            if self.evidence:
                raise ValueError("An unknown requirement cannot contain evidence")
        elif not self.evidence:
            raise ValueError("A documented requirement requires evidence")

        return self


class TechnicalExtractionResult(_Record):
    """Define the extraction response before evidence validation."""

    equipment: EquipmentOverview
    sources: list[DocumentSource]
    requirements: list[TechnicalRequirement]


def structured_output_schema() -> dict:
    """Generate the JSON schema for structured output."""
    schema = TechnicalExtractionResult.model_json_schema(mode="validation")
    for name in ("NumericSpecification", "RangeValue", "TolerancedValue"):
        definition = schema["$defs"][name]
        definition["properties"]["tolerance"].pop("default", None)
        definition["required"].append("tolerance")
    return schema
