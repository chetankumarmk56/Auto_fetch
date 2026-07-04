"""Pipeline orchestrator — portable, zero CLI dependencies.

Responsibilities:
  * build the shared HTTP + OpenAI clients from environment keys,
  * assemble the ordered strategy chain and the validation gate,
  * for each doc type: consult the cache, then run strategies in order,
    validating every candidate until one is accepted (fail-closed); HTML landing
    pages are followed to their manual PDF links (Fix 1),
  * resolve the manual first, then the warranty from that same PDF; if the manual
    fails, try the provenance fallback (Fix 3) before giving up.

Public entry point: `run_pipeline(...)`.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import httpx

from collections import deque

from autofetch import cache
from autofetch.browser import playwright_available, render_and_extract
from autofetch.config import (
    CACHE_DIR,
    ENV_OPENAI_KEY,
    ENV_SERPAPI_KEY,
    MAX_LANDING_PDF_LINKS,
    OUTPUT_DIR,
    PLAYWRIGHT_ENABLED,
    PROVENANCE_MIN_CONFIDENCE,
    WARRANTY_PRESENCE_THRESHOLD,
)
from autofetch.discovery import (
    discover_document_urls,
    looks_like_manual_or_doc,
    rank_manual_links,
)
from autofetch.domains import (
    SOURCE_TIER_THIRD_PARTY,
    is_official_url,
    official_domains_for,
    source_tier_for,
    third_party_note,
)
from autofetch.http_client import fetch_text, make_client
from autofetch.models import (
    STATUS_COMPLETE,
    STATUS_FAILED,
    Attempt,
    FetchCandidate,
    FetchResult,
    ValidationResult,
)
from autofetch.strategies import FetchStrategy, build_strategies
from autofetch.validator import Validator

# Fix 3 (provenance) lives in its own module to keep this orchestrator readable.
from autofetch.provenance import resolve_manual_via_provenance

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("_", text.strip().lower()).strip("_")


def _is_pdf_url(url: str) -> bool:
    """True if the URL path points at a .pdf (so it's a document, not a page)."""
    path = url.split("?", 1)[0].split("#", 1)[0].lower()
    return path.endswith(".pdf")


def _norm_alnum(text: str) -> str:
    return _SLUG_RE.sub("", text.lower())


def _save_pdf(
    output_dir: Path,
    manufacturer: str,
    model: str,
    doc_type: str,
    data: bytes,
) -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    name = f"{_slug(manufacturer)}__{_slug(model)}__{_slug(doc_type)}.pdf"
    path = output_dir / name
    path.write_bytes(data)
    return str(path)


def _summarize_failure(doc_type: str, attempts: list[Attempt]) -> str:
    """Change 2: an honest, categorised explanation of WHY auto-fetch failed.

    Reads the recorded attempts and picks the most specific, actionable category:
      - dynamic/JS delivery (a model-specific doc exists but is served client-side
        or via a media endpoint we couldn't retrieve) → manual upload required,
      - only generic (non-model-specific) documents were found,
      - documents were found but none was a valid doc of the required type/model,
      - no relevant documents at all.
    """
    dynamic = False        # model-specific doc behind dynamic/JS delivery
    generic = False        # a real brand doc was found, but it didn't name the model
    saw_document = False    # at least one candidate reached LLM validation
    for a in attempts:
        reason = (a.reason or "").lower()
        if "client-side rendered" in reason:
            dynamic = True
        if a.strategy == "provenance" and any(
            s in reason for s in ("download failed", "not a pdf", "404")
        ):
            # a model-confirmed source pointed to a doc we couldn't fetch
            dynamic = True
        v = a.validation
        if v is not None:
            saw_document = True
            if v.manufacturer_confirmed and v.model_match_type == "none":
                generic = True

    label = "manual" if doc_type == "manual" else doc_type
    if dynamic:
        return (
            f"Model-specific {label} is served via dynamic/JS delivery and could not be "
            "retrieved without a browser — manual upload required."
        )
    if generic:
        return (
            f"Only generic (non-model-specific) {label}s were found — none names this exact "
            "model or a series/range that includes it."
        )
    if saw_document:
        return f"Documents were found but none was a valid {label} for this model."
    return "No relevant documents found."


def _complete_result(
    doc_type: str,
    accepted_url: str,
    source_label: str,
    pdf_bytes: bytes,
    validation,
    attempts: list[Attempt],
    *,
    manufacturer: str,
    model: str,
    output_dir: Path,
    logger: logging.Logger,
    provenance: dict | None = None,
    note_override: str | None = None,
) -> FetchResult:
    """Persist an accepted PDF and build the labelled complete FetchResult."""
    local_path = _save_pdf(output_dir, manufacturer, model, doc_type, pdf_bytes)
    tier = source_tier_for(accepted_url, official_domains_for(manufacturer))
    note = note_override or (
        third_party_note(accepted_url) if tier == SOURCE_TIER_THIRD_PARTY else None
    )
    logger.info("[%s] ACCEPTED (%s): %s", doc_type, tier, accepted_url)
    return FetchResult(
        doc_type=doc_type,
        status=STATUS_COMPLETE,
        source=source_label,
        source_tier=tier,
        note=note,
        local_path=local_path,
        validation=validation,
        attempts=attempts,
        provenance=provenance,
    )


async def _landing_child_candidates(
    http_client: httpx.AsyncClient,
    landing_url: str,
    parent: FetchCandidate,
    doc_type: str,
    manufacturer: str,
    model: str,
    logger: logging.Logger,
) -> tuple[list[FetchCandidate], str]:
    """Fix 1: fetch an HTML landing page and extract manual/document links.

    Fetches with the browser UA, parses for direct manual PDF links AND scans the
    raw source/inline JSON for embedded document / media-endpoint URLs. Returns
    (children, reason) so the caller can distinguish "followed and found nothing"
    (likely client-side rendered) from "followed and found N links" and from
    "couldn't fetch the page at all". Children are depth-1 (not re-expanded).
    """
    try:
        html = await fetch_text(http_client, landing_url)
    except Exception as exc:
        logger.debug("[%s] landing fetch failed %s: %s", doc_type, landing_url, exc)
        return ([], f"HTML landing page could not be fetched ({type(exc).__name__})")

    # Direct PDFs + embedded doc/media endpoints, kept only if they look like a
    # manual/document (drops brand catalogs, service plans, images, etc.).
    found = discover_document_urls(html, landing_url)
    links = rank_manual_links([u for u in found if looks_like_manual_or_doc(u, model)])
    links = links[:MAX_LANDING_PDF_LINKS]
    domains = official_domains_for(manufacturer)

    if not links:
        logger.info(
            "[%s] followed %s but found no manual link (client-side rendered?)",
            doc_type,
            landing_url,
        )
        return ([], "HTML page contains no extractable manual link (likely client-side rendered)")

    logger.info("[%s] followed landing page %s -> %d document link(s)", doc_type, landing_url, len(links))
    children = [
        FetchCandidate(
            url=link,
            doc_type=doc_type,
            strategy=parent.strategy,
            source_detail=f"via landing page {landing_url}",
            source_tier=source_tier_for(link, domains),
            via_landing=True,
        )
        for link in links
    ]
    return (children, f"HTML page followed → {len(children)} document link(s) queued for validation")


async def _rendered_fallback(
    official_pages: dict[str, FetchCandidate],
    manufacturer: str,
    model: str,
    doc_type: str,
    *,
    validator: Validator,
    http_client: httpx.AsyncClient,
    output_dir: Path,
    attempts: list[Attempt],
    logger: logging.Logger,
) -> FetchResult | None:
    """Playwright FALLBACK: fires only after the static path has failed.

    Renders each official JS page in a headless browser, extracts the resolved
    manual/warranty PDF link, and feeds it to the SAME validator. If normal
    validation rejects it only for not naming the model (the Whirlpool pattern),
    accept via provenance — the rendered page IS the model's official page and
    links this exact document. Returns a complete result or None.
    """
    domains = official_domains_for(manufacturer)
    # Render model-specific pages first (their URL names the model), then cap.
    model_norm = _norm_alnum(model)
    pages = sorted(official_pages, key=lambda u: model_norm in _norm_alnum(u), reverse=True)
    for page_url in pages[:2]:  # cap browser launches
        logger.info("[%s] static path failed; rendering official page (headless browser): %s", doc_type, page_url)
        rendered = await render_and_extract(page_url, model, logger)
        if not rendered.ok:
            attempts.append(Attempt("playwright", page_url, False, f"browser render failed: {rendered.error}"))
            continue

        urls = rendered.manual_urls if doc_type == "manual" else rendered.warranty_urls
        if not urls:  # backup: PDFs the page actually requested over the network
            urls = [u for u in rendered.captured_pdf_urls if looks_like_manual_or_doc(u, model)]
        if not urls:
            attempts.append(Attempt("playwright", page_url, False, "rendered page exposed no matching document link"))
            continue

        for url in urls[:MAX_LANDING_PDF_LINKS]:
            cand = FetchCandidate(
                url=url,
                doc_type=doc_type,
                strategy="playwright",
                source_detail=f"rendered page {page_url}",
                source_tier=source_tier_for(url, domains),
                via_landing=True,
                rendered_from=page_url,
            )
            outcome = await validator.validate(http_client, cand, manufacturer, model)

            # Same validator decides. If it passes outright (doc names the model), great.
            if outcome.accepted and outcome.pdf_bytes is not None:
                attempts.append(Attempt("playwright", url, True, outcome.reason, outcome.validation))
                return _complete_result(
                    doc_type, url, f"rendered page: {url}", outcome.pdf_bytes,
                    outcome.validation, attempts, manufacturer=manufacturer, model=model,
                    output_dir=output_dir, logger=logger,
                    note_override="resolved via rendered page (headless browser)",
                )

            # Provenance: the model-confirmed rendered page links this exact doc.
            if rendered.model_confirmed:
                cls = await validator.classify_document(http_client, url, manufacturer, doc_type)
                # Manufacturer is confirmed by provenance when the doc is hosted on
                # the official domain and linked from the model's official page —
                # so we don't require the brand name inside the doc body (logos are
                # often images, not extractable text).
                doc_is_official = is_official_url(url, domains)
                if (
                    cls.is_correct_type
                    and cls.confidence >= PROVENANCE_MIN_CONFIDENCE
                    and (cls.manufacturer_confirmed or doc_is_official)
                    and cls.pdf_bytes is not None
                ):
                    validation = ValidationResult(
                        match=True, manufacturer_confirmed=True, model_confirmed=True,
                        confidence=cls.confidence,
                        reason=(
                            f"Model {model} confirmed by the official page {page_url}, which "
                            f"links this {doc_type} (model not printed in the document body)."
                        ),
                        model_match_type="provenance",
                    )
                    attempts.append(Attempt("playwright", url, True, "resolved via rendered page (provenance)", validation))
                    return _complete_result(
                        doc_type, url, f"rendered-page provenance: {url}", cls.pdf_bytes,
                        validation, attempts, manufacturer=manufacturer, model=model,
                        output_dir=output_dir, logger=logger,
                        provenance={"model_confirmed_by": page_url, doc_type: url,
                                    "resolved_via": "rendered page (headless browser)"},
                        note_override="resolved via rendered page (headless browser)",
                    )

            mt = outcome.validation.model_match_type if outcome.validation else "n/a"
            attempts.append(Attempt("playwright", url, False, f"rendered doc not accepted (match_type={mt})", outcome.validation))
    return None


async def _walk_strategies(
    manufacturer: str,
    model: str,
    doc_type: str,
    *,
    strategies: list[FetchStrategy],
    validator: Validator,
    http_client: httpx.AsyncClient,
    output_dir: Path,
    logger: logging.Logger,
    prior_attempts: list[Attempt] | None = None,
    seed_official_pages: list[str] | None = None,
) -> FetchResult:
    """Run the tiered strategy chain for a doc type (no cache handling).

    Returns a complete result on the first accepted candidate, else failed.
    `prior_attempts` are carried into the result so a caller can record earlier
    steps (e.g. the warranty extract-from-manual attempt) in the same record.
    HTML landing-page candidates are followed to their manual PDF links (Fix 1).
    `seed_official_pages` pre-seeds the Playwright render fallback (e.g. the
    warranty lane reusing the official page the manual lane already rendered).
    """
    attempts: list[Attempt] = list(prior_attempts or [])
    domains = official_domains_for(manufacturer)
    official_pages: dict[str, FetchCandidate] = {}  # official JS pages for render fallback
    for page in seed_official_pages or []:
        official_pages[page] = FetchCandidate(
            url=page, doc_type=doc_type, strategy="seed", source_detail="seed",
            source_tier="official",
        )

    for strategy in strategies:
        try:
            candidates = await strategy.fetch(manufacturer, model, doc_type)
        except Exception as exc:  # a broken strategy must not kill the run
            logger.debug("[%s] strategy %s raised: %s", doc_type, strategy.name, exc)
            attempts.append(
                Attempt(
                    strategy=strategy.name,
                    url="",
                    accepted=False,
                    reason=f"strategy error: {exc!s}",
                )
            )
            continue

        if not candidates:
            continue

        # A queue so discovered landing-page children can be appended and tried.
        queue: deque[FetchCandidate] = deque(candidates)
        while queue:
            candidate = queue.popleft()
            logger.info(
                "[%s] validating candidate via %s: %s",
                doc_type,
                candidate.strategy,
                candidate.url,
            )
            outcome = await validator.validate(
                http_client, candidate, manufacturer, model
            )

            if outcome.accepted and outcome.pdf_bytes is not None:
                attempts.append(
                    Attempt(
                        strategy=candidate.strategy,
                        url=candidate.url,
                        accepted=True,
                        reason=outcome.reason,
                        validation=outcome.validation,
                    )
                )
                return _complete_result(
                    doc_type,
                    candidate.url,
                    f"{candidate.strategy}: {candidate.url}",
                    outcome.pdf_bytes,
                    outcome.validation,
                    attempts,
                    manufacturer=manufacturer,
                    model=model,
                    output_dir=output_dir,
                    logger=logger,
                )

            # Escalation to the Playwright render fallback: remember ANY candidate
            # on an official domain that is a PAGE (not a direct .pdf) and that we
            # could not resolve statically — whether it 403'd, timed out, errored,
            # or returned a JS skeleton. A real browser often loads what the static
            # prefix-fetch is blocked from. The fallback fires only if the whole
            # static path below fails.
            if (
                not candidate.via_landing
                and not _is_pdf_url(candidate.url)
                and is_official_url(candidate.url, domains)
            ):
                official_pages.setdefault(candidate.url, candidate)

            # Fix 1: an HTML landing page is followed (once) to its document
            # links; record a reason that distinguishes "found N" from "found
            # nothing (client-side rendered)" rather than a bare "non-PDF".
            if outcome.landing_page_url and not candidate.via_landing:
                children, reason = await _landing_child_candidates(
                    http_client,
                    outcome.landing_page_url,
                    candidate,
                    doc_type,
                    manufacturer,
                    model,
                    logger,
                )
                attempts.append(
                    Attempt(
                        strategy=candidate.strategy,
                        url=candidate.url,
                        accepted=False,
                        reason=reason,
                        validation=outcome.validation,
                    )
                )
                queue.extend(children)
                continue

            logger.info("[%s] rejected: %s", doc_type, outcome.reason)
            attempts.append(
                Attempt(
                    strategy=candidate.strategy,
                    url=candidate.url,
                    accepted=False,
                    reason=outcome.reason,
                    validation=outcome.validation,
                )
            )

    # Static path exhausted. LAST-RESORT fallback (Playwright): render the official
    # JS pages we hit in a headless browser and try their resolved document links.
    if PLAYWRIGHT_ENABLED and official_pages and playwright_available():
        rendered_result = await _rendered_fallback(
            official_pages,
            manufacturer,
            model,
            doc_type,
            validator=validator,
            http_client=http_client,
            output_dir=output_dir,
            attempts=attempts,
            logger=logger,
        )
        if rendered_result is not None:
            return rendered_result

    logger.info("[%s] FAILED after %d attempt(s)", doc_type, len(attempts))
    return FetchResult(
        doc_type=doc_type,
        status=STATUS_FAILED,
        attempts=attempts,
        failure_summary=_summarize_failure(doc_type, attempts),
    )


async def _fetch_one(
    manufacturer: str,
    model: str,
    doc_type: str,
    *,
    strategies: list[FetchStrategy],
    validator: Validator,
    http_client: httpx.AsyncClient,
    output_dir: Path,
    cache_dir: Path,
    use_cache: bool,
    logger: logging.Logger,
) -> FetchResult:
    """Resolve a single doc type: cache → strategy chain → cache save."""
    if use_cache:
        cached = cache.load(cache_dir, manufacturer, model, doc_type)
        if cached is not None:
            logger.info("[%s] cache hit (status=%s)", doc_type, cached.status)
            return cached

    result = await _walk_strategies(
        manufacturer,
        model,
        doc_type,
        strategies=strategies,
        validator=validator,
        http_client=http_client,
        output_dir=output_dir,
        logger=logger,
    )
    if use_cache:
        cache.save(cache_dir, manufacturer, model, result)
    return result


async def _resolve_warranty(
    manufacturer: str,
    model: str,
    manual_result: FetchResult,
    *,
    strategies: list[FetchStrategy],
    validator: Validator,
    http_client: httpx.AsyncClient,
    output_dir: Path,
    cache_dir: Path,
    use_cache: bool,
    logger: logging.Logger,
) -> FetchResult:
    """Warranty resolution (Change 2): extract-from-manual first, then fall back.

    Order:
      1. cache
      2. if the manual is complete, scan its already-downloaded PDF for a warranty
         section; if present, build the warranty result from it
         (source="extracted-from-manual", same local_path, status=complete)
      3. otherwise fall back to the standalone warranty search + validation path
      4. if neither yields warranty terms, status=failed (as before)
    """
    doc_type = "warranty"
    if use_cache:
        cached = cache.load(cache_dir, manufacturer, model, doc_type)
        if cached is not None:
            logger.info("[%s] cache hit (status=%s)", doc_type, cached.status)
            return cached

    attempts: list[Attempt] = []

    # 1. Extract from the manual we already downloaded ---------------------
    if manual_result.status == STATUS_COMPLETE and manual_result.local_path:
        pdf_bytes: bytes | None = None
        try:
            pdf_bytes = Path(manual_result.local_path).read_bytes()
        except Exception as exc:  # file vanished / unreadable — fall through
            logger.debug("[%s] could not read manual PDF: %s", doc_type, exc)

        if pdf_bytes is not None:
            logger.info(
                "[%s] scanning manual for warranty terms: %s",
                doc_type,
                manual_result.local_path,
            )
            extraction = await validator.extract_warranty_from_manual(
                pdf_bytes, manufacturer, model
            )
            passed = (
                extraction.has_warranty
                and extraction.confidence >= WARRANTY_PRESENCE_THRESHOLD
            )
            attempts.append(
                Attempt(
                    strategy="extracted-from-manual",
                    url=manual_result.local_path,
                    accepted=passed,
                    reason=extraction.reason,
                )
            )
            if passed:
                logger.info("[%s] EXTRACTED from manual", doc_type)
                # Inherit the manual's source tier: warranty terms live in that
                # same PDF, so they came from wherever the manual came from.
                result = FetchResult(
                    doc_type=doc_type,
                    status=STATUS_COMPLETE,
                    source="extracted-from-manual",
                    source_tier=manual_result.source_tier,
                    note=manual_result.note,
                    local_path=manual_result.local_path,
                    attempts=attempts,
                    warranty_summary=extraction.summary,
                )
                if use_cache:
                    cache.save(cache_dir, manufacturer, model, result)
                return result
            logger.info(
                "[%s] no warranty section in manual: %s", doc_type, extraction.reason
            )

    # 2. Fall back to a standalone warranty search -------------------------
    # If the manual was resolved by rendering an official page, that same page has
    # the Warranty button — seed the render fallback with it (the warranty search
    # uses filetype:pdf and never surfaces the HTML page itself).
    seed_pages: list[str] = []
    prov = manual_result.provenance or {}
    if "rendered page" in str(prov.get("resolved_via", "")) and prov.get("model_confirmed_by"):
        seed_pages.append(prov["model_confirmed_by"])

    logger.info("[%s] falling back to standalone warranty search", doc_type)
    result = await _walk_strategies(
        manufacturer,
        model,
        doc_type,
        strategies=strategies,
        validator=validator,
        http_client=http_client,
        output_dir=output_dir,
        logger=logger,
        prior_attempts=attempts,
        seed_official_pages=seed_pages,
    )
    if use_cache:
        cache.save(cache_dir, manufacturer, model, result)
    return result


async def run_pipeline(
    manufacturer: str,
    model: str,
    *,
    use_cache: bool = True,
    logger: logging.Logger | None = None,
    output_dir: str | os.PathLike[str] = OUTPUT_DIR,
    cache_dir: str | os.PathLike[str] = CACHE_DIR,
) -> dict[str, FetchResult]:
    """Fetch + validate the manual, then resolve the warranty from it.

    Runs SEQUENTIALLY: the manual is resolved first so a confirmed manual PDF is
    available to extract the warranty from (warranty resolution reuses it before
    falling back to a standalone search). Returns a mapping
    {"manual": FetchResult, "warranty": FetchResult}. Never raises for expected
    failures — each doc type resolves to complete/failed. Secrets are read from
    the environment here (the CLI loads the .env first).
    """
    log = logger or logging.getLogger("autofetch")
    out_path = Path(output_dir)
    cache_path = Path(cache_dir)

    serpapi_key = os.getenv(ENV_SERPAPI_KEY)
    openai_key = os.getenv(ENV_OPENAI_KEY)

    # Construct the OpenAI client lazily; None => validation fails closed.
    openai_client = None
    if openai_key:
        try:
            from openai import AsyncOpenAI

            openai_client = AsyncOpenAI(api_key=openai_key)
        except Exception as exc:  # missing package / bad init
            log.debug("could not construct OpenAI client: %s", exc)
    else:
        log.debug("no %s set; validation will fail closed", ENV_OPENAI_KEY)

    if not serpapi_key:
        log.debug("no %s set; search tier will fall through", ENV_SERPAPI_KEY)

    async with make_client() as http_client:
        strategies = build_strategies(http_client, serpapi_key, logger=log)
        validator = Validator(openai_client, logger=log)

        try:
            # Warranty resolution reuses the manual's already-downloaded PDF
            # (Change 2), so the manual must complete first — these now run
            # sequentially rather than concurrently.
            manual_result = await _fetch_one(
                manufacturer,
                model,
                "manual",
                strategies=strategies,
                validator=validator,
                http_client=http_client,
                output_dir=out_path,
                cache_dir=cache_path,
                use_cache=use_cache,
                logger=log,
            )

            # Fix 3: only if the normal flow failed, try the provenance fallback —
            # a model-confirmed source (spec sheet / official page) that points to
            # a specific manual lets us accept it as model_match_type="provenance".
            if manual_result.status != STATUS_COMPLETE:
                prov = await resolve_manual_via_provenance(
                    manufacturer,
                    model,
                    serpapi_key=serpapi_key,
                    validator=validator,
                    http_client=http_client,
                    logger=log,
                    prior_attempts=manual_result.attempts,
                )
                if prov.resolved and prov.pdf_bytes is not None and prov.manual_url:
                    manual_result = _complete_result(
                        "manual",
                        prov.manual_url,
                        f"provenance: {prov.manual_url}",
                        prov.pdf_bytes,
                        prov.validation,
                        prov.attempts,
                        manufacturer=manufacturer,
                        model=model,
                        output_dir=out_path,
                        logger=log,
                        provenance=prov.provenance,
                    )
                    if use_cache:
                        cache.save(cache_path, manufacturer, model, manual_result)
                else:
                    # Keep failed, but carry the provenance attempts for visibility
                    # and recategorise the failure over the full attempt history.
                    manual_result.attempts = prov.attempts
                    manual_result.failure_summary = _summarize_failure(
                        "manual", prov.attempts
                    )

            warranty_result = await _resolve_warranty(
                manufacturer,
                model,
                manual_result,
                strategies=strategies,
                validator=validator,
                http_client=http_client,
                output_dir=out_path,
                cache_dir=cache_path,
                use_cache=use_cache,
                logger=log,
            )
        finally:
            if openai_client is not None:
                try:
                    await openai_client.close()
                except Exception:  # best-effort cleanup
                    pass

    return {"manual": manual_result, "warranty": warranty_result}
