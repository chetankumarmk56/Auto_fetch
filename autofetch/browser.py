"""Playwright rendering fallback for JavaScript-rendered official pages.

LAST-RESORT tier: some manufacturer owner's-center pages (e.g. Whirlpool, behind
Akamai) render their "Manual del Usuario" / "Warranty" download buttons via JS
after load, and gate a static fetch (403 / HTTP2 reset). A real headless browser
runs the JS so the resolved PDF URLs become visible; we also capture network
requests so a dynamic media-endpoint URL is taken from what the page ACTUALLY
requests rather than guessed.

This module is self-contained and imports Playwright lazily, so the rest of the
harness works unchanged if Playwright isn't installed. It never raises — a hung
or blocked render degrades to an empty result.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from autofetch.config import (
    PLAYWRIGHT_CHANNEL,
    PLAYWRIGHT_TIMEOUT_MS,
    RENDERED_MANUAL_LINK_TEXT,
    RENDERED_WARRANTY_LINK_TEXT,
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_DOC_REQ_RE = re.compile(r"getmediatype|\.pdf|/documents?/|literature", re.IGNORECASE)


def _norm(text: str) -> str:
    return _ALNUM_RE.sub("", text.lower())


@dataclass
class RenderedDocs:
    """Result of rendering an official page and extracting its document links."""

    ok: bool
    model_confirmed: bool = False
    manual_urls: list[str] = field(default_factory=list)
    warranty_urls: list[str] = field(default_factory=list)
    captured_pdf_urls: list[str] = field(default_factory=list)
    error: str | None = None


# Process-lifetime cache so the manual and warranty lanes (which run separately)
# don't render the same official page twice. Keyed by (url, model); the pages are
# model-specific, so this is safe and just avoids a redundant ~8s browser launch.
_RENDER_CACHE: dict[tuple[str, str], "RenderedDocs"] = {}


def playwright_available() -> bool:
    """True if the Playwright async API can be imported."""
    try:
        import playwright.async_api  # noqa: F401
    except Exception:
        return False
    return True


async def _launch(pw, logger: logging.Logger):
    """Launch Chrome (preferred) then bundled Chromium; return browser or None."""
    args = ["--disable-blink-features=AutomationControlled"]
    # Real Chrome first — its fingerprint clears Akamai where bundled Chromium is
    # reset (ERR_HTTP2_PROTOCOL_ERROR). Fall back to bundled Chromium otherwise.
    for channel in (PLAYWRIGHT_CHANNEL, None):
        try:
            if channel:
                b = await pw.chromium.launch(headless=True, channel=channel, args=args)
            else:
                b = await pw.chromium.launch(headless=True, args=args)
            logger.info("[render] launched browser channel=%s", channel or "bundled-chromium")
            return b
        except Exception as exc:
            logger.info("[render] launch (channel=%s) failed: %s", channel, str(exc)[:120])
    return None


async def render_and_extract(url: str, model: str, logger: logging.Logger) -> RenderedDocs:
    """Render `url` in a headless browser and extract manual/warranty PDF links.

    Bounded by PLAYWRIGHT_TIMEOUT_MS; never raises. Cached per (url, model) for the
    process lifetime so the manual and warranty lanes don't render the same page
    twice. Prefers real link hrefs and, as a backup, PDF/media URLs captured from
    the page's own network requests.
    """
    cache_key = (url, model)
    if cache_key in _RENDER_CACHE:
        logger.debug("[render] cache hit %s", url)
        return _RENDER_CACHE[cache_key]
    result = await _render_uncached(url, model, logger)
    _RENDER_CACHE[cache_key] = result
    return result


async def _render_uncached(url: str, model: str, logger: logging.Logger) -> RenderedDocs:
    """The actual render (see render_and_extract, the cached wrapper)."""
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:
        return RenderedDocs(ok=False, error=f"playwright not available: {exc!s}")

    captured: list[str] = []
    try:
        async with async_playwright() as pw:
            browser = await _launch(pw, logger)
            if browser is None:
                return RenderedDocs(ok=False, error="could not launch a browser")
            try:
                context = await browser.new_context(
                    user_agent=_UA, viewport={"width": 1366, "height": 900}, locale="en-US"
                )
                await context.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
                )
                page = await context.new_page()
                page.on(
                    "request",
                    lambda r: captured.append(r.url) if _DOC_REQ_RE.search(r.url) else None,
                )
                resp = await page.goto(
                    url, wait_until="domcontentloaded", timeout=PLAYWRIGHT_TIMEOUT_MS
                )
                if resp is not None and resp.status >= 400:
                    return RenderedDocs(ok=False, error=f"render HTTP {resp.status}")
                # Let client-side JS resolve the document links.
                try:
                    await page.wait_for_load_state("networkidle", timeout=12_000)
                except Exception:
                    pass  # networkidle can legitimately never settle; proceed
                # The document links often load LATE (after networkidle), so wait
                # for a PDF anchor to actually appear before extracting — this is
                # what makes extraction reliable instead of timing-flaky.
                try:
                    await page.wait_for_selector("a[href*='.pdf']", timeout=8_000)
                except Exception:
                    pass  # genuinely no PDF links — extract whatever is there

                anchors = await page.eval_on_selector_all(
                    "a",
                    "els => els.map(e => ({t:(e.innerText||e.textContent||'').trim(), h:e.href}))",
                )
                content = await page.content()
            finally:
                await browser.close()
    except Exception as exc:  # timeout / navigation reset / anything — degrade
        logger.debug("playwright render failed %s: %s", url, exc)
        return RenderedDocs(ok=False, error=f"render failed: {type(exc).__name__}")

    model_confirmed = bool(_norm(model)) and (
        _norm(model) in _norm(url) or _norm(model) in _norm(content)
    )

    def pick(hints: tuple[str, ...]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for a in anchors:
            href = (a.get("h") or "").strip()
            text = (a.get("t") or "").lower()
            if not href or ".pdf" not in href.lower():
                continue
            # Match on link TEXT or the HREF itself: some links carry the label in
            # the text ("Complete Owner's Guide" → bynder CDN), others encode it in
            # the filename ("owners-manual-w11197727.pdf") with empty/late text.
            haystack = f"{text} {href.lower()}"
            if any(hint in haystack for hint in hints) and href not in seen:
                seen.add(href)
                out.append(href)
        return out

    manual_urls = pick(RENDERED_MANUAL_LINK_TEXT)
    warranty_urls = pick(RENDERED_WARRANTY_LINK_TEXT)
    captured_pdfs = [u for u in dict.fromkeys(captured) if u.lower().endswith(".pdf")]

    logger.info(
        "[render] %s -> manual=%d warranty=%d captured=%d model_confirmed=%s",
        url,
        len(manual_urls),
        len(warranty_urls),
        len(captured_pdfs),
        model_confirmed,
    )
    return RenderedDocs(
        ok=True,
        model_confirmed=model_confirmed,
        manual_urls=manual_urls,
        warranty_urls=warranty_urls,
        captured_pdf_urls=captured_pdfs,
    )
