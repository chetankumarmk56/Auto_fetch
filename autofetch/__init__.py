"""autofetch — portable auto-fetch pipeline for product manuals & warranties.

This package has ZERO CLI dependencies and is meant to be lifted into a larger
codebase as-is. The CLI (`fetch.py`) is a thin wrapper over `run_pipeline`.
"""

from __future__ import annotations

from autofetch.models import (
    Attempt,
    FetchCandidate,
    FetchResult,
    ValidationResult,
)
from autofetch.pipeline import run_pipeline

__all__ = [
    "run_pipeline",
    "FetchResult",
    "FetchCandidate",
    "ValidationResult",
    "Attempt",
]
