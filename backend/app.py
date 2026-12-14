"""
Initializes the donapt web application and connects its backend
components with the web interface.
"""

from pathlib import Path

from backend.workflow.lifecycle import EvaluationLifecycle


def start_backend(temporary_root: Path | None = None) -> EvaluationLifecycle:
    return EvaluationLifecycle(temporary_root)
