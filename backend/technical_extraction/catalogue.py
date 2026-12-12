"""Define the technical parameter catalogue and retrieval
queries used during technical specification extraction.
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

Quantity = Literal["voltage", "frequency", "temperature", "relative_humidity", "length"]

_YES_NO_CHOICES = ("yes", "no")


@dataclass(frozen=True)
class Parameter:
    """Describe a catalogue parameter and the value forms it permits."""

    category: Category
    description: str
    quantity: Quantity | None = None
    choices: tuple[str, ...] = ()
    public_name: str | None = None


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
        "power_supply", "External electrical power supply required for normal equipment operation, including necessary battery charging.", choices=_YES_NO_CHOICES,
        public_name="Electricity supply",
    ),
    "voltage": Parameter(
        "power_supply", "Voltage of the external electrical power supply.", "voltage",
        public_name="Supply voltage",
    ),
    "frequency": Parameter(
        "power_supply", "Frequency of the external AC power supply.", "frequency",
        public_name="Supply frequency",
    ),
    "current_type": Parameter(
        "power_supply", "Current type of the external electrical power supply.", choices=("AC", "DC", "both"),
        public_name="Current type",
    ),
    # environmental conditions
    "operating_temperature": Parameter(
        "environmental_conditions", "Operating temperature", "temperature",
        public_name="Operating temperature",
    ),
    "operating_humidity": Parameter(
        "environmental_conditions", "Operating relative humidity", "relative_humidity",
        public_name="Operating relative humidity",
    ),
    "operating_altitude": Parameter(
        "environmental_conditions", "Operating altitude", "length",
        public_name="Operating altitude",
    ),
    # infrastructure and installation
    "specific_installation_required": Parameter(
        "infrastructure_and_installation", "Specific infrastructure, mounting, connections or installation arrangements required at the receiving facility, excluding routine equipment preparation before use.", choices=_YES_NO_CHOICES,
        public_name="Installation requirements",
    ),
    "water_supply_required": Parameter(
        "infrastructure_and_installation", "External water supply required for equipment operation, including water needed by applicable accessories, but excluding water used only for cleaning or reprocessing.", choices=_YES_NO_CHOICES,
        public_name="Water supply",
    ),
    # accessories and consumables
    "accessories_required": Parameter(
        "accessories_and_consumables", "Accessories or additional components necessary for equipment operation or for a specific supported configuration.", choices=_YES_NO_CHOICES,
        public_name="Accessories",
    ),
    "consumables_required": Parameter(
        "accessories_and_consumables", "Replaceable, disposable or depleted materials and components necessary for equipment operation or for a specific supported configuration.", choices=_YES_NO_CHOICES,
        public_name="Consumables",
    ),
    # maintenance and spare parts
    "periodic_maintenance_required": Parameter(
        "maintenance_and_spare_parts", "Periodic maintenance requirement", choices=_YES_NO_CHOICES,
        public_name="Periodic maintenance",
    ),
    "specialised_technician_required": Parameter(
        "maintenance_and_spare_parts", "Specialised technical personnel requirement", choices=_YES_NO_CHOICES,
        public_name="Specialised technician",
    ),
    # cleaning and reprocessing
    "cleaning_required": Parameter(
        "cleaning_and_reprocessing", "Cleaning requirement", choices=_YES_NO_CHOICES,
        public_name="Cleaning",
    ),
    "disinfection_required": Parameter(
        "cleaning_and_reprocessing", "Disinfection requirement", choices=_YES_NO_CHOICES,
        public_name="Disinfection",
    ),
    "sterilisation_required": Parameter(
        "cleaning_and_reprocessing", "Sterilisation requirement", choices=_YES_NO_CHOICES,
        public_name="Sterilization",
    ),
    # staff training
    "training_required": Parameter(
        "staff_training", "Specific training requirement", choices=_YES_NO_CHOICES,
        public_name="Staff training",
    ),
    # equipment condition and service life
    "service_life": Parameter(
        "equipment_condition_and_service_life", "Declared equipment service life",
        public_name="Service life",
    ),
    "pre_use_inspection_required": Parameter(
        "equipment_condition_and_service_life", "Inspection or verification before commissioning", choices=_YES_NO_CHOICES,
        public_name="Pre-use inspection",
    ),
}

EXTRACTION_GUIDANCE: dict[Category, tuple[str, ...]] = {
    "power_supply": (
        "Power and current ratings, electrical connections, grounding and protection",
        "Supply stability, backup power, battery availability and runtime",
    ),
    "environmental_conditions": (
        "Operating pressure, condensation, ingress protection and environmental performance restrictions",
    ),
    "infrastructure_and_installation": (
        "Clearance, dimensions, weight, ventilation, mounting and support",
        "Water quality, pressure and flow, drainage, and medical gas supplies",
        "Connectivity and commissioning requirements",
    ),
    "accessories_and_consumables": (
        "Required accessories, consumables, reagents and other materials",
        "Compatibility, replacement intervals and reuse restrictions",
    ),
    "maintenance_and_spare_parts": (
        "Maintenance and calibration activities, intervals, spare parts and component replacement",
        "Tools, software, repair restrictions and technical support",
    ),
    "cleaning_and_reprocessing": (
        "Cleaning, disinfection and sterilisation methods and frequencies",
        "Required equipment, materials and water quality, and prohibited methods or products",
    ),
    "staff_training": (
        "Professional qualifications and manufacturer, function, installation, maintenance or reprocessing training",
    ),
    "equipment_condition_and_service_life": (
        "Operating-hour and cycle limits, component lifetimes and retirement criteria",
        "Functional and safety tests, used equipment and refurbishment restrictions",
    ),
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
