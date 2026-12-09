"""Define the technical parameter catalogue, supported structured conditions,
and retrieval queries used during technical specification extraction.
"""


from dataclasses import dataclass
from typing import Literal, get_args

Category = Literal[
    "power_supply",
    "environmental_conditions",
    "infrastructure_and_installation",
    "accessories_and_consumables",
    "maintenance_and_spare_parts",
    "cleaning_and_reprocessing",
    "staff_training",
    "equipment_condition_and_service_life",
]
CATEGORIES = get_args(Category)

ValueType = Literal["choice", "unknown", "numeric", "range", "set", "text"]
Quantity = Literal[
    "voltage", "frequency", "active_power", "apparent_power", "current",
    "temperature", "relative_humidity", "length", "pressure", "mass",
    "volumetric_flow", "time", "cycles",
]

_NUMERIC = ("numeric", "range", "set")
_INTERVAL = (*_NUMERIC, "text")
_CHOICE = ("choice",)
_TEXT = ("text",)
_YES_NO_CHOICES = ("yes", "no")


@dataclass(frozen=True)
class Parameter:
    """Describe a catalogue parameter and the value forms it permits."""

    category: Category
    description: str
    essential: bool
    value_types: tuple[ValueType, ...]
    quantity: Quantity | None = None
    choices: tuple[str, ...] = ()

    @property
    def allowed_types(self) -> tuple[ValueType, ...]:
        """Every essential parameter may be reported as unknown."""
        return (*self.value_types, "unknown") if self.essential else self.value_types


@dataclass(frozen=True)
class ConditionParameter:
    """Define a structured condition parameter and its allowed values."""

    description: str
    quantity: Quantity | None = None
    choices: tuple[str, ...] = ()

    @property
    def allowed_types(self) -> tuple[ValueType, ...]:
        """Return the allowed value types."""
        return ("choice",) if self.choices else _NUMERIC


@dataclass(frozen=True)
class RetrievalQuery:
    """Define lexical and semantic search queries."""

    topic: str
    essential: bool
    lexical: str
    semantic: str
    include_model: bool = False

    def for_model(self, model: str) -> tuple[str, str]:
        """Return search queries with the model name when required."""
        if self.include_model:
            return f"{self.lexical} {model}", f"{self.semantic} {model}"
        return self.lexical, self.semantic


PARAMETERS: dict[str, Parameter] = {
    # power supply
    "electricity_required": Parameter(
        "power_supply", "Electrical power requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "voltage": Parameter(
        "power_supply", "Input voltage", True, _NUMERIC, "voltage",
    ),
    "frequency": Parameter(
        "power_supply", "Supply frequency, where applicable", True, _NUMERIC, "frequency",
    ),
    "current_type": Parameter(
        "power_supply", "Current type", True, _CHOICE, choices=("AC", "DC", "both"),
    ),
    "active_power": Parameter(
        "power_supply", "Active power", False, _NUMERIC, "active_power",
    ),
    "apparent_power": Parameter(
        "power_supply", "Apparent power", False, _NUMERIC, "apparent_power",
    ),
    "current": Parameter(
        "power_supply", "Current intensity", False, _NUMERIC, "current",
    ),
    "power_supply_stability": Parameter(
        "power_supply", "Power supply stability and continuity", False, _TEXT,
    ),
    "battery_present": Parameter(
        "power_supply", "Battery availability", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "battery_runtime": Parameter(
        "power_supply", "Battery operating time", False, _NUMERIC, "time",
    ),
    "backup_power_required": Parameter(
        "power_supply", "Backup power requirement", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "grounding_required": Parameter(
        "power_supply", "Protective grounding", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "electrical_connections_and_protections": Parameter(
        "power_supply", "Electrical connections and protections", False, _TEXT,
    ),
    "electrical_installation_requirements": Parameter(
        "power_supply", "Special electrical installation requirements", False, _TEXT,
    ),
    # environmental conditions
    "operating_temperature": Parameter(
        "environmental_conditions", "Operating temperature", True, _NUMERIC, "temperature",
    ),
    "operating_humidity": Parameter(
        "environmental_conditions", "Operating relative humidity", True, _NUMERIC, "relative_humidity",
    ),
    "operating_altitude": Parameter(
        "environmental_conditions", "Operating altitude", True, _NUMERIC, "length",
    ),
    "operating_pressure": Parameter(
        "environmental_conditions", "Operating atmospheric pressure", False, _NUMERIC, "pressure",
    ),
    "condensation_allowed": Parameter(
        "environmental_conditions", "Condensation permitted", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "ingress_protection": Parameter(
        "environmental_conditions", "Protection against dust and water ingress", False, _TEXT,
    ),
    "environmental_performance_restrictions": Parameter(
        "environmental_conditions", "Environment-dependent performance restrictions", False, _TEXT,
    ),
    # infrastructure and installation
    "specific_installation_required": Parameter(
        "infrastructure_and_installation", "Specific installation requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "water_supply_required": Parameter(
        "infrastructure_and_installation", "Water supply requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "clearance": Parameter(
        "infrastructure_and_installation", "Minimum space and clearance", False, _NUMERIC, "length",
    ),
    "width": Parameter(
        "infrastructure_and_installation", "Installation-relevant width", False, _NUMERIC, "length",
    ),
    "height": Parameter(
        "infrastructure_and_installation", "Installation-relevant height", False, _NUMERIC, "length",
    ),
    "depth": Parameter(
        "infrastructure_and_installation", "Installation-relevant depth", False, _NUMERIC, "length",
    ),
    "weight": Parameter(
        "infrastructure_and_installation", "Installation-relevant weight", False, _NUMERIC, "mass",
    ),
    "ventilation_requirements": Parameter(
        "infrastructure_and_installation", "Ventilation requirements", False, _TEXT,
    ),
    "support_requirements": Parameter(
        "infrastructure_and_installation", "Surface and support requirements", False, _TEXT,
    ),
    "water_pressure": Parameter(
        "infrastructure_and_installation", "Water supply pressure", False, _NUMERIC, "pressure",
    ),
    "water_flow_rate": Parameter(
        "infrastructure_and_installation", "Water flow rate", False, _NUMERIC, "volumetric_flow",
    ),
    "water_quality": Parameter(
        "infrastructure_and_installation", "Water quality", False, _TEXT,
    ),
    "drainage_required": Parameter(
        "infrastructure_and_installation", "Drainage requirement", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "medical_gas_required": Parameter(
        "infrastructure_and_installation", "Medical gas supply requirement", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "medical_gas_type": Parameter(
        "infrastructure_and_installation", "Medical gas type", False, _TEXT,
    ),
    "gas_pressure": Parameter(
        "infrastructure_and_installation", "Gas supply pressure", False, _NUMERIC, "pressure",
    ),
    "gas_flow_rate": Parameter(
        "infrastructure_and_installation", "Gas flow rate", False, _NUMERIC, "volumetric_flow",
    ),
    "connectivity_requirements": Parameter(
        "infrastructure_and_installation", "Connectivity requirements", False, _TEXT,
    ),
    "commissioning_requirements": Parameter(
        "infrastructure_and_installation", "Commissioning requirements", False, _TEXT,
    ),
    # accessories and consumables
    "accessories_required": Parameter(
        "accessories_and_consumables", "Additional necessary accessories", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "consumables_required": Parameter(
        "accessories_and_consumables", "Consumable requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "required_accessory": Parameter(
        "accessories_and_consumables", "Required accessory", False, _TEXT,
    ),
    "required_consumable": Parameter(
        "accessories_and_consumables", "Required consumable", False, _TEXT,
    ),
    "accessory_compatibility": Parameter(
        "accessories_and_consumables", "Accessory compatibility restrictions", False, _TEXT,
    ),
    "consumable_compatibility": Parameter(
        "accessories_and_consumables", "Consumable compatibility restrictions", False, _TEXT,
    ),
    "replacement_interval": Parameter(
        "accessories_and_consumables", "Replacement interval", False, _INTERVAL, "time",
    ),
    "reuse_restrictions": Parameter(
        "accessories_and_consumables", "Reuse restrictions", False, _TEXT,
    ),
    "required_reagent": Parameter(
        "accessories_and_consumables", "Required reagent", False, _TEXT,
    ),
    "required_material": Parameter(
        "accessories_and_consumables", "Other required materials", False, _TEXT,
    ),
    # maintenance and spare parts
    "periodic_maintenance_required": Parameter(
        "maintenance_and_spare_parts", "Periodic maintenance requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "specialised_technician_required": Parameter(
        "maintenance_and_spare_parts", "Specialised technical personnel requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "maintenance_activity": Parameter(
        "maintenance_and_spare_parts", "Required maintenance activity", False, _TEXT,
    ),
    "maintenance_interval": Parameter(
        "maintenance_and_spare_parts", "Maintenance interval", False, _INTERVAL, "time",
    ),
    "calibration_required": Parameter(
        "maintenance_and_spare_parts", "Calibration requirement", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "calibration_interval": Parameter(
        "maintenance_and_spare_parts", "Calibration interval", False, _INTERVAL, "time",
    ),
    "required_spare_part": Parameter(
        "maintenance_and_spare_parts", "Required spare part", False, _TEXT,
    ),
    "component_replacement_interval": Parameter(
        "maintenance_and_spare_parts", "Periodic component replacement interval", False, _INTERVAL, "time",
    ),
    "required_tools": Parameter(
        "maintenance_and_spare_parts", "Required specialised tools", False, _TEXT,
    ),
    "maintenance_software": Parameter(
        "maintenance_and_spare_parts", "Required maintenance software", False, _TEXT,
    ),
    "repair_restrictions": Parameter(
        "maintenance_and_spare_parts", "Repair restrictions", False, _TEXT,
    ),
    "technical_support_restrictions": Parameter(
        "maintenance_and_spare_parts", "Technical support restrictions", False, _TEXT,
    ),
    # cleaning and reprocessing
    "cleaning_required": Parameter(
        "cleaning_and_reprocessing", "Cleaning requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "disinfection_required": Parameter(
        "cleaning_and_reprocessing", "Disinfection requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "sterilisation_required": Parameter(
        "cleaning_and_reprocessing", "Sterilisation requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "cleaning_method": Parameter(
        "cleaning_and_reprocessing", "Permitted cleaning method", False, _TEXT,
    ),
    "disinfection_method": Parameter(
        "cleaning_and_reprocessing", "Permitted disinfection method", False, _TEXT,
    ),
    "sterilisation_method": Parameter(
        "cleaning_and_reprocessing", "Permitted sterilisation method", False, _TEXT,
    ),
    "required_reprocessing_material": Parameter(
        "cleaning_and_reprocessing", "Required products and materials", False, _TEXT,
    ),
    "reprocessing_prohibitions": Parameter(
        "cleaning_and_reprocessing", "Prohibited methods and products", False, _TEXT,
    ),
    "required_reprocessing_equipment": Parameter(
        "cleaning_and_reprocessing", "Required reprocessing equipment", False, _TEXT,
    ),
    "reprocessing_water_quality": Parameter(
        "cleaning_and_reprocessing", "Water quality for reprocessing", False, _TEXT,
    ),
    "cleaning_frequency": Parameter(
        "cleaning_and_reprocessing", "Cleaning frequency", False, _INTERVAL, "time",
    ),
    "disinfection_frequency": Parameter(
        "cleaning_and_reprocessing", "Disinfection frequency", False, _INTERVAL, "time",
    ),
    "sterilisation_frequency": Parameter(
        "cleaning_and_reprocessing", "Sterilisation frequency", False, _INTERVAL, "time",
    ),
    # staff training
    "training_required": Parameter(
        "staff_training", "Specific training requirement", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "professional_qualifications": Parameter(
        "staff_training", "Required professional qualifications", False, _TEXT,
    ),
    "training_requirements": Parameter(
        "staff_training", "Specific training requirements", False, _TEXT,
    ),
    "manufacturer_training_required": Parameter(
        "staff_training", "Manufacturer-provided or manufacturer-authorised training requirement", False, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "function_specific_training": Parameter(
        "staff_training", "Training for specific functions", False, _TEXT,
    ),
    "maintenance_training": Parameter(
        "staff_training", "Maintenance training", False, _TEXT,
    ),
    "installation_training": Parameter(
        "staff_training", "Installation training", False, _TEXT,
    ),
    "reprocessing_training": Parameter(
        "staff_training", "Reprocessing training", False, _TEXT,
    ),
    # equipment condition and service life
    "service_life": Parameter(
        "equipment_condition_and_service_life", "Declared equipment service life", True, _NUMERIC, "time",
    ),
    "pre_use_inspection_required": Parameter(
        "equipment_condition_and_service_life", "Inspection or verification before commissioning", True, _CHOICE, choices=_YES_NO_CHOICES,
    ),
    "operating_hours_limit": Parameter(
        "equipment_condition_and_service_life", "Operating hour limit", False, _NUMERIC, "time",
    ),
    "usage_cycles_limit": Parameter(
        "equipment_condition_and_service_life", "Usage cycle limit", False, _NUMERIC, "cycles",
    ),
    "functional_tests": Parameter(
        "equipment_condition_and_service_life", "Required functional tests", False, _TEXT,
    ),
    "safety_tests": Parameter(
        "equipment_condition_and_service_life", "Required safety tests", False, _TEXT,
    ),
    "used_equipment_restrictions": Parameter(
        "equipment_condition_and_service_life", "Restrictions concerning used equipment", False, _TEXT,
    ),
    "refurbishment_requirements": Parameter(
        "equipment_condition_and_service_life", "Refurbishment requirements", False, _TEXT,
    ),
    "component_service_life": Parameter(
        "equipment_condition_and_service_life", "Service life of critical components", False, _NUMERIC, "time",
    ),
    "retirement_criteria": Parameter(
        "equipment_condition_and_service_life", "Equipment retirement criteria", False, _TEXT,
    ),
}

CONDITION_PARAMETERS = {
    "equipment_condition": ConditionParameter(
        "Reported equipment condition",
        choices=("new", "used_functional", "used_with_faults", "used_unknown"),
    ),
    "electricity_reliability": ConditionParameter(
        "Electricity availability and reliability",
        choices=("reliable", "occasional_interruptions", "frequent_or_prolonged_interruptions", "no_electricity"),
    ),
    "main_power_source": ConditionParameter(
        "Main electricity source", choices=("grid", "generator", "solar", "combination", "other"),
    ),
    "supply_voltage": ConditionParameter("Main supply voltage", "voltage"),
    "supply_frequency": ConditionParameter("Main supply frequency", "frequency"),
    "backup_power_available": ConditionParameter("Backup power availability", choices=_YES_NO_CHOICES),
    "ambient_temperature": ConditionParameter("Ambient temperature", "temperature"),
    "ambient_humidity": ConditionParameter("Ambient relative humidity", "relative_humidity"),
    "altitude": ConditionParameter("Geocoded altitude", "length"),
    "temperature_control": ConditionParameter("Indoor temperature control", choices=_YES_NO_CHOICES),
    "humidity_control": ConditionParameter("Indoor humidity control", choices=_YES_NO_CHOICES),
    "clean_water_available": ConditionParameter("Reliable clean water", choices=_YES_NO_CHOICES),
    "cleaning_disinfection_available": ConditionParameter("Cleaning and disinfection", choices=_YES_NO_CHOICES),
    "sterilisation_available": ConditionParameter("Sterilisation availability", choices=_YES_NO_CHOICES),
    "maintenance_available": ConditionParameter("Maintenance services", choices=_YES_NO_CHOICES),
    "trained_staff_available": ConditionParameter("Trained staff", choices=_YES_NO_CHOICES),
}


RETRIEVAL_QUERIES = (
    RetrievalQuery(
        "Voltage", True,
        "voltage input mains VAC VDC electrical supply",
        "Required electrical input voltage and accepted voltage ranges.",
    ),
    RetrievalQuery(
        "Frequency", True,
        "frequency Hz mains AC power supply",
        "Required electrical supply frequency.",
    ),
    RetrievalQuery(
        "Electrical supply", True,
        "power supply electrical consumption watt VA ampere AC DC",
        "Electrical supply requirements and power consumption.",
    ),
    RetrievalQuery(
        "Continuity and backup", False,
        "battery backup UPS outage interruption grounding protection",
        "Requirements for continuous power, backup supply and electrical protection.",
    ),
    RetrievalQuery(
        "Temperature", True,
        "operating temperature ambient limits Celsius Fahrenheit",
        "Permitted operating temperature and ambient temperature restrictions.",
    ),
    RetrievalQuery(
        "Humidity", True,
        "operating relative humidity RH condensation noncondensing",
        "Permitted operating humidity and condensation restrictions.",
    ),
    RetrievalQuery(
        "Altitude and pressure", True,
        "operating altitude elevation sea level atmospheric pressure hPa kPa",
        "Operating altitude and atmospheric pressure limits.",
    ),
    RetrievalQuery(
        "Other environment", False,
        "environmental conditions dust water ingress IP protection",
        "Environmental restrictions affecting equipment operation.",
    ),
    RetrievalQuery(
        "Installation", True,
        "installation clearance ventilation mounting space placement commissioning",
        "Facility and physical installation requirements.",
    ),
    RetrievalQuery(
        "Water", True,
        "water supply pressure flow purity distilled deionized drainage",
        "Required water supply, water quality and drainage conditions.",
    ),
    RetrievalQuery(
        "Gases and auxiliary services", False,
        "medical gas oxygen air pressure flow connection network infrastructure",
        "Medical gas supply, connectivity and auxiliary infrastructure requirements.",
    ),
    RetrievalQuery(
        "Accessories", True,
        "required accessories compatible components attachments",
        "Accessories necessary for the intended operation of the equipment.",
    ),
    RetrievalQuery(
        "Consumables", True,
        "consumables disposable reagents supplies replacement single use",
        "Required consumables, replacement intervals and reuse restrictions.",
    ),
    RetrievalQuery(
        "Maintenance", True,
        "preventive maintenance schedule interval service inspection calibration",
        "Required maintenance, calibration and periodic inspections.",
    ),
    RetrievalQuery(
        "Spare parts and resources", True,
        "spare parts replacement tools authorized service repair support",
        "Required spare parts, maintenance resources and service restrictions.",
    ),
    RetrievalQuery(
        "Cleaning", True,
        "cleaning clean detergent wipe rinse prohibited",
        "Required and permitted cleaning methods and materials.",
    ),
    RetrievalQuery(
        "Disinfection", True,
        "disinfection disinfect disinfectant agents chemical",
        "Required and permitted disinfection methods and products.",
    ),
    RetrievalQuery(
        "Sterilisation", True,
        "sterilization sterilize autoclave steam reprocessing",
        "Sterilization requirements and permitted reprocessing methods.",
    ),
    RetrievalQuery(
        "Training", True,
        "staff training trained qualified personnel operator authorized user qualifications",
        "Training and professional qualifications required to operate, install and maintain the equipment.",
    ),
    RetrievalQuery(
        "Service life", True,
        "service life lifespan lifetime operating hours cycles end of life",
        "Expected equipment service life and usage limits.",
    ),
    RetrievalQuery(
        "Condition and verification", True,
        "functional inspection safety test refurbishment used equipment commissioning",
        "Equipment condition, inspection and safety verification requirements before use.",
    ),
    RetrievalQuery(
        "Model and variant scope", True,
        "model variant configuration differences applicability version",
        "Differences in technical requirements between equipment models, variants and configurations.", include_model=True,
    ),
    RetrievalQuery(
        "Equipment description", True,
        "device description intended use intended purpose product overview application indications",
        "Description of the medical device, its intended purpose and main clinical function.",
    ),
)
