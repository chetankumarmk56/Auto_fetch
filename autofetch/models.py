"""Plain data objects that flow through the pipeline.

Stdlib dataclasses only — no third-party deps — so this module is trivially
portable into another codebase. Each type carries `to_dict()` for JSON output
and `from_dict()` so cached results can be rehydrated back into real objects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from autofetch.config import CONFIDENCE_THRESHOLD

# Allowed doc types. Kept as a tuple so callers can validate cheaply.
DOC_TYPES: tuple[str, ...] = ("manual", "warranty")

# Allowed result statuses.
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"

# Allowed model_match_type values.
#   exact / series_range — model confirmed FROM THE DOCUMENT ITSELF; both pass
#     the normal gate.
#   provenance — the model was NOT confirmed in the document body, but a separate
#     model-confirmed source (spec sheet / official product page) specifically
#     points to this document. Accepted only via the provenance path, never by
#     the normal validator gate (so it can't loosen model matching).
#   none — no model evidence; fails.
MODEL_MATCH_TYPES: tuple[str, ...] = ("exact", "series_range", "provenance", "none")
MODEL_MATCH_PASSING: tuple[str, ...] = ("exact", "series_range")


@dataclass
class FetchCandidate:
    """A possible document surfaced by a strategy, prior to validation."""

    url: str
    doc_type: str
    strategy: str            # name of the strategy that produced it
    source_detail: str       # the search/lookup URL that led here (provenance)
    title: str | None = None
    # "official" | "third_party" — used to order official candidates first.
    source_tier: str = "third_party"
    # True if this candidate was discovered by following an HTML landing page
    # (Fix 1). Prevents a discovered page from being expanded again (depth 1).
    via_landing: bool = False
    # Set to the model-confirmed official page URL when this candidate's link was
    # extracted by the Playwright rendering tier — enables provenance acceptance.
    rendered_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "doc_type": self.doc_type,
            "strategy": self.strategy,
            "source_detail": self.source_detail,
            "title": self.title,
            "source_tier": self.source_tier,
            "via_landing": self.via_landing,
            "rendered_from": self.rendered_from,
        }


@dataclass
class ValidationResult:
    """The verdict returned by the LLM validation gate.

    Mirrors the strict JSON contract the model is asked to return.
    """

    match: bool
    manufacturer_confirmed: bool
    model_confirmed: bool
    confidence: float
    reason: str
    # "exact" | "series_range" | "none". A series-range manual (same product
    # line, target model within the covered range) is a legitimate match.
    model_match_type: str = "none"

    @property
    def accepted(self) -> bool:
        """The single source of truth for the acceptance rule.

        Fails closed: every condition must hold, including the tunable
        confidence threshold from config. A model match counts when it is either
        'exact' or 'series_range'; 'none' fails. We require BOTH model_confirmed
        and a passing match_type so an inconsistent LLM reply fails closed.
        """
        return (
            self.match
            and self.manufacturer_confirmed
            and self.model_confirmed
            and self.model_match_type in MODEL_MATCH_PASSING
            and self.confidence >= CONFIDENCE_THRESHOLD
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "match": self.match,
            "manufacturer_confirmed": self.manufacturer_confirmed,
            "model_confirmed": self.model_confirmed,
            "model_match_type": self.model_match_type,
            "confidence": self.confidence,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ValidationResult":
        """Build from an LLM/JSON payload, coercing types defensively."""
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        # Normalise unknown/missing match types to "none" (fail closed).
        match_type = str(data.get("model_match_type", "none")).strip().lower()
        if match_type not in MODEL_MATCH_TYPES:
            match_type = "none"
        return cls(
            match=bool(data.get("match", False)),
            manufacturer_confirmed=bool(data.get("manufacturer_confirmed", False)),
            model_confirmed=bool(data.get("model_confirmed", False)),
            confidence=confidence,
            reason=str(data.get("reason", "")),
            model_match_type=match_type,
        )


@dataclass
class Attempt:
    """A record of one candidate that was tried and why it was accepted/rejected."""

    strategy: str
    url: str
    accepted: bool
    reason: str
    validation: ValidationResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "url": self.url,
            "accepted": self.accepted,
            "reason": self.reason,
            "validation": self.validation.to_dict() if self.validation else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Attempt":
        raw_validation = data.get("validation")
        return cls(
            strategy=str(data.get("strategy", "")),
            url=str(data.get("url", "")),
            accepted=bool(data.get("accepted", False)),
            reason=str(data.get("reason", "")),
            validation=ValidationResult.from_dict(raw_validation) if raw_validation else None,
        )


@dataclass
class FetchResult:
    """The final, structured outcome for a single doc type."""

    doc_type: str
    status: str                              # STATUS_COMPLETE | STATUS_FAILED
    source: str | None = None                # "<strategy>: <url>" when complete
    local_path: str | None = None            # saved PDF path when complete
    validation: ValidationResult | None = None
    attempts: list[Attempt] = field(default_factory=list)
    cached: bool = False                     # True if served from cache
    # "official" | "third_party" for a complete result; None when failed.
    source_tier: str | None = None
    # Honest fallback note when served from a third-party source; None otherwise.
    note: str | None = None
    # Populated only for a warranty extracted from the manual (Change 2): the
    # structured summary of the warranty terms found in the manual PDF.
    warranty_summary: dict[str, Any] | None = None
    # Populated only when accepted via the provenance path (Fix 3): the evidence
    # chain — {"model_confirmed_by": <spec-sheet/page url>, "manual": <manual url>}.
    provenance: dict[str, Any] | None = None
    # Populated on a FAILED result: an honest, categorised reason auto-fetch
    # couldn't succeed (dynamic/JS delivery, only-generic, none found, …).
    failure_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_type": self.doc_type,
            "status": self.status,
            "source": self.source,
            "source_tier": self.source_tier,
            "note": self.note,
            "local_path": self.local_path,
            "validation": self.validation.to_dict() if self.validation else None,
            "attempts": [a.to_dict() for a in self.attempts],
            "cached": self.cached,
            "warranty_summary": self.warranty_summary,
            "provenance": self.provenance,
            "failure_summary": self.failure_summary,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FetchResult":
        raw_validation = data.get("validation")
        return cls(
            doc_type=str(data.get("doc_type", "")),
            status=str(data.get("status", STATUS_FAILED)),
            source=data.get("source"),
            local_path=data.get("local_path"),
            validation=ValidationResult.from_dict(raw_validation) if raw_validation else None,
            attempts=[Attempt.from_dict(a) for a in data.get("attempts", [])],
            cached=bool(data.get("cached", False)),
            source_tier=data.get("source_tier"),
            note=data.get("note"),
            warranty_summary=data.get("warranty_summary"),
            provenance=data.get("provenance"),
            failure_summary=data.get("failure_summary"),
        )
