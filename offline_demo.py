"""
Runs donapt with simulated assessment results for manual
frontend testing without calling external APIs.
"""

import os
from datetime import date
from time import monotonic, sleep
from types import SimpleNamespace

import requests

from backend.app import create_app
from backend.environmental_data.location import COUNTRY_NAMES, Location
from backend.integrations.open_meteo import OpenMeteoError
from backend.reporting import pdf
from backend.reporting.generator import _CONDITION_LABELS
from backend.reporting.report import AssessmentReport, ReportCategory, ReportFinding, ReportSource
from backend.web import routes
from backend.workflow import lifecycle


def create_offline_app():
    """Replace provider entry points only in this development process."""
    origin = os.environ.get("DONAPT_ORIGIN", "https://127.0.0.1:8443")
    if origin != "https://127.0.0.1:8443":
        raise ValueError("The offline demo requires https://127.0.0.1:8443.")
    rate = float(os.environ.get("DONAPT_DEMO_CLOCK_RATE", "1"))
    started = monotonic()
    requests.adapters.HTTPAdapter.send = _block_network
    lifecycle.AssessmentWorkflow = DemoWorkflow
    routes.search_locations = _search
    routes.generate_pdf = _pdf
    return create_app(origin=origin, clock=lambda: (monotonic() - started) * rate)


def _block_network(*args, **kwargs):
    raise AssertionError("Outbound HTTP is disabled in the offline demo.")


def _search(query, country):
    if query.casefold() == "offline":
        raise OpenMeteoError("Simulated unavailable location service.")
    places = (
        Location(id=1, name="Bilbao", country_code="ES", country="Spain", admin1="Basque Country",
                 latitude=43.26, longitude=-2.93),
        Location(id=2, name="Bilbao", country_code="ES", country="Spain", admin1="Basque Country",
                 admin2="Biscay", latitude=43.27, longitude=-2.95),
        Location(id=3, name="Paris", country_code="FR", country="France", admin1="Île-de-France",
                 latitude=48.85, longitude=2.35),
    )
    return tuple(place for place in places if place.country_code == country
                 and query.casefold() in place.name.casefold())


def _pdf(report):
    if report.model.casefold() == "pdf error":
        raise RuntimeError("Simulated PDF generation failure.")
    return pdf.generate_pdf(report)


class DemoWorkflow:
    """Exercise the real lifecycle without calling external services."""

    def __init__(self, initial, *, workspace, on_stage):
        self.initial = initial
        self.model = initial.model
        self.scenario = self.model.casefold()
        self.answered = False
        self.report = None
        self.outcome = None

    def advance(self):
        sleep(20 if self.scenario == "slow" else 3)
        if self.scenario == "clarify" and not self.answered:
            return (SimpleNamespace(name="X100-A"), SimpleNamespace(name="X100-B"))
        if self.scenario == "fail once":
            raise RuntimeError("Simulated assessment failure.")
        if self.scenario == "unable":
            self.outcome = "Unable to assess"
            return ()
        self.outcome = {
            "incompatible": "Incompatibilities identified",
            "compatible": "No incompatibilities identified",
        }.get(self.scenario, "Further assessment required")
        self.report = _report(self.initial, self.model, self.outcome, self.scenario)
        return ()

    def retry(self, stage):
        self.scenario = "report"
        return self.advance()

    def apply_clarification(self, choice, model):
        if model and model.casefold() == self.model.casefold():
            raise ValueError("Please enter a more specific model or version.")
        if model:
            self.model = model
        self.answered = True


def _report(initial, model, outcome, scenario):
    findings = (
        ReportFinding("Supply frequency", "Incompatible", "50 Hz only.", "The reported supply is 60 Hz."),
        ReportFinding("Backup power", "Potential risk", "Continuous power.", "Confirm backup capacity."),
        ReportFinding("Grounding", "Not confirmed", "Protective earth.", "Grounding has not been confirmed."),
        ReportFinding("Supply voltage", "Compatible", "230 V.", "The reported supply matches."),
    )
    if scenario == "compatible":
        findings = findings[-1:]
    elif scenario not in ("incompatible",):
        findings = findings[1:]
    minimal = scenario == "minimal"
    return AssessmentReport(
        initial.manufacturer, model, "Medical device", _CONDITION_LABELS[initial.answers.equipment_condition],
        "A sample device for offline review.",
        f"{initial.answers.locality}, {COUNTRY_NAMES[initial.answers.country]}", date(2026, 12, 16),
        outcome, "Review the findings before making a donation decision.",
        (ReportCategory("Power supply", findings),),
        () if minimal else ("Confirm the electrical supply before shipment.",),
        () if minimal else (ReportSource("Sample equipment manual", "https://example.invalid/manual.pdf"),),
    )
