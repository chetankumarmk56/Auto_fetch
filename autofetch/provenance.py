"""Fix 3 — provenance fallback for manuals that don't name the consumer model.

Some manufacturers (e.g. Whirlpool) name manuals by internal document number, and
the consumer model never appears in the manual body — so an official, correct
manual is rejected with match_type=none. This fallback fires ONLY after the
normal manual flow has failed, and accepts a manual only when a *model-confirmed*
source (a spec sheet or official product page that explicitly names the exact
model) specifically points to that manual.

Guardrail (both required):
  (a) the source explicitly names the exact target model, AND
  (b) the source is on an official domain OR explicitly references the manual doc.
It never accepts a generic manufacturer manual just because nothing better exists.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field

import httpx
from pypdf import PdfReader

from autofetch.config import (
    MAX_LANDING_PDF_LINKS,
    MAX_PROVENANCE_SOURCES,
    MAX_SEARCH_RESULTS,
    MANUAL_LINK_HINTS,
    PROVENANCE_MIN_CONFIDENCE,
    SERPAPI_ENDPOINT,
    SERPAPI_ENGINE,
    SPEC_SOURCE_QUERY_TERMS,
)
from autofetch.discovery import (
    discover_pdf_links,
    extract_pdf_annotation_uris,
    rank_manual_links,
    text_names_model,
)
from autofetch.domains import is_official_url, official_domains_for
from autofetch.http_client import DownloadError, NotPdfError, download_pdf, fetch_text
from autofetch.models import Attempt, ValidationResult

# Link text that means "not the owner's manual" even if it also matches a hint.
_NON_MANUAL_HINTS = (
    "warranty", "dimension", "energy", "spec", "catalog", "catalogue", "parts",
    "rebate", "quick", "recipe",
)


@dataclass
class ProvenanceOutcome:
    """What the provenance path produced; the pipeline finalises a success."""

    resolved: bool
    attempts: list[Attempt] = field(default_factory=list)
    manual_url: str | None = None
    pdf_bytes: bytes | None = None
    validation: ValidationResult | None = None
    provenance: dict | None = None


def _looks_like_manual_link(link: str) -> bool:
    low = link.lower()
    if any(bad in low for bad in _NON_MANUAL_HINTS):
        return False
    return any(hint in low or hint.replace(" ", "") in low.replace(" ", "") for hint in MANUAL_LINK_HINTS)


async def _serpapi_links(client: httpx.AsyncClient, key: str, query: str) -> list[str]:
    try:
        resp = await client.get(
            SERPAPI_ENDPOINT,
            params={"engine": SERPAPI_ENGINE, "q": query, "num": MAX_SEARCH_RESULTS, "api_key": key},
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return []
    if isinstance(payload, dict) and payload.get("error"):
        return []
    return [it.get("link") for it in (payload.get("organic_results") or []) if it.get("link")]


async def _find_sources(
    manufacturer: str,
    model: str,
    key: str,
    domains: list[str],
    client: httpx.AsyncClient,
    logger: logging.Logger,
) -> list[str]:
    """Find candidate model-confirming sources: spec sheets + official pages."""
    spec_terms = " OR ".join(f'"{t}"' for t in SPEC_SOURCE_QUERY_TERMS)
    seen: set[str] = set()
    ordered: list[str] = []

    def add(urls: list[str]) -> None:
        for u in urls:
            if u and u not in seen:
                seen.add(u)
                ordered.append(u)

    if domains:
        sites = " OR ".join(f"site:{d}" for d in domains)
        # official spec sheets (PDF) and official product pages (HTML)
        add(await _serpapi_links(client, key, f'{manufacturer} {model} ({spec_terms}) filetype:pdf ({sites})'))
        add(await _serpapi_links(client, key, f'{manufacturer} {model} ({sites})'))
    # open-web spec sheets as a last resort
    add(await _serpapi_links(client, key, f'{manufacturer} {model} ({spec_terms}) filetype:pdf'))

    official = [u for u in ordered if is_official_url(u, domains)]
    other = [u for u in ordered if not is_official_url(u, domains)]
    return official + other


async def _inspect_source(
    src_url: str,
    model: str,
    domains: list[str],
    client: httpx.AsyncClient,
    logger: logging.Logger,
) -> tuple[bool, list[str], bool]:
    """Return (model_named_by_source, manual_links, source_is_official)."""
    src_official = is_official_url(src_url, domains)

    # Try the source as a PDF spec sheet first.
    pdf: bytes | None = None
    try:
        pdf = await download_pdf(client, src_url)
    except NotPdfError:
        pdf = None  # it's an HTML page — handled below
    except (DownloadError, Exception):
        return (False, [], src_official)

    if pdf is not None:
        try:
            reader = PdfReader(io.BytesIO(pdf))
            text = "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception:
            text = ""
        confirmed = text_names_model(text, model)
        # A spec sheet points to its docs via embedded hyperlink annotations.
        links = [l for l in rank_manual_links(extract_pdf_annotation_uris(pdf)) if _looks_like_manual_link(l)]
        return (confirmed, links, src_official)

    # Otherwise treat it as an HTML product/support page.
    try:
        html = await fetch_text(client, src_url)
    except Exception:
        return (False, [], src_official)
    confirmed = text_names_model(html, model) or text_names_model(src_url, model)
    links = [l for l in rank_manual_links(discover_pdf_links(html, src_url)) if _looks_like_manual_link(l)]
    return (confirmed, links, src_official)


async def resolve_manual_via_provenance(
    manufacturer: str,
    model: str,
    *,
    serpapi_key: str | None,
    validator,
    http_client: httpx.AsyncClient,
    logger: logging.Logger,
    prior_attempts: list[Attempt] | None = None,
) -> ProvenanceOutcome:
    """Attempt to resolve the manual via a model-confirmed source (see module doc)."""
    attempts: list[Attempt] = list(prior_attempts or [])
    if not serpapi_key:
        return ProvenanceOutcome(resolved=False, attempts=attempts)

    domains = official_domains_for(manufacturer)
    logger.info("[manual/provenance] seeking a model-confirmed source (spec sheet / product page)")
    sources = await _find_sources(manufacturer, model, serpapi_key, domains, http_client, logger)

    for src_url in sources[:MAX_PROVENANCE_SOURCES]:
        confirmed, manual_links, src_official = await _inspect_source(
            src_url, model, domains, http_client, logger
        )
        if not confirmed:
            logger.debug("[manual/provenance] source does not name %s: %s", model, src_url)
            continue
        # Guardrail (b): must be official OR explicitly reference the manual.
        if not (src_official or manual_links):
            continue
        if not manual_links:
            logger.info(
                "[manual/provenance] model-confirmed source has no manual link: %s", src_url
            )
            continue

        logger.info(
            "[manual/provenance] model-confirmed source %s -> %d manual link(s)",
            src_url,
            len(manual_links),
        )
        for manual_url in manual_links[:MAX_LANDING_PDF_LINKS]:
            cls = await validator.classify_document(
                http_client, manual_url, manufacturer, "manual"
            )
            passed = (
                cls.is_correct_type
                and cls.manufacturer_confirmed
                and cls.confidence >= PROVENANCE_MIN_CONFIDENCE
            )
            attempts.append(
                Attempt(
                    strategy="provenance",
                    url=manual_url,
                    accepted=passed,
                    reason=f"via model-confirmed {src_url}: {cls.reason}",
                )
            )
            if passed and cls.pdf_bytes is not None:
                validation = ValidationResult(
                    match=True,
                    manufacturer_confirmed=True,
                    model_confirmed=True,
                    confidence=cls.confidence,
                    reason=(
                        f"Model {model} confirmed by {src_url}; that model-confirmed "
                        "source links this manual (model not printed in the manual body)."
                    ),
                    model_match_type="provenance",
                )
                logger.info("[manual/provenance] RESOLVED via %s -> %s", src_url, manual_url)
                return ProvenanceOutcome(
                    resolved=True,
                    attempts=attempts,
                    manual_url=manual_url,
                    pdf_bytes=cls.pdf_bytes,
                    validation=validation,
                    provenance={"model_confirmed_by": src_url, "manual": manual_url},
                )

    return ProvenanceOutcome(resolved=False, attempts=attempts)
