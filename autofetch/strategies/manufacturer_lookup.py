"""Tier 1: manufacturer support-site lookup.

If the manufacturer is in the lookup table, build its search URL, fetch the
page, scrape candidate PDF links, and rank them by relevance to the model and
doc type. Otherwise return `[]` and let the pipeline fall through to search.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote, urljoin

import httpx

from autofetch.config import (
    DOC_TYPE_KEYWORDS,
    MANUFACTURER_LOOKUP,
    MAX_LOOKUP_CANDIDATES,
)
from autofetch.domains import official_domains_for, source_tier_for
from autofetch.http_client import fetch_text
from autofetch.models import FetchCandidate
from autofetch.strategies.base import FetchStrategy

# Matches href="...pdf" / href='...pdf?query' (case-insensitive).
_PDF_HREF_RE = re.compile(
    r"""href\s*=\s*["']([^"']+?\.pdf(?:\?[^"']*)?)["']""",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    """Lowercase and strip non-alphanumerics for loose substring matching."""
    return _NON_ALNUM.sub("", text.lower())


def _extract_pdf_links(html: str, base_url: str) -> list[str]:
    """Return de-duplicated, absolute PDF URLs in document order."""
    seen: set[str] = set()
    out: list[str] = []
    for match in _PDF_HREF_RE.finditer(html):
        absolute = urljoin(base_url, match.group(1))
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    return out


def _rank_links(links: list[str], model: str, doc_type: str) -> list[str]:
    """Order links: model-match first, then doc-type keyword, then original order."""
    model_key = _norm(model)
    keywords = DOC_TYPE_KEYWORDS.get(doc_type, ())

    def score(link: str) -> tuple[int, int]:
        low = link.lower()
        model_hit = 1 if model_key and model_key in _norm(link) else 0
        kw_hit = 1 if any(k in low for k in keywords) else 0
        return (model_hit, kw_hit)

    # Stable sort on descending score keeps original order within a tier.
    return sorted(links, key=score, reverse=True)


class ManufacturerLookupStrategy(FetchStrategy):
    """Scrapes a manufacturer's support search page for candidate PDFs."""

    name = "manufacturer_lookup"

    def __init__(
        self,
        client: httpx.AsyncClient,
        lookup: dict[str, str] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._client = client
        # Default to the shared table, but allow injection for testing/extension.
        self._lookup = lookup if lookup is not None else MANUFACTURER_LOOKUP
        self._log = logger or logging.getLogger("autofetch")

    async def fetch(
        self,
        manufacturer: str,
        model: str,
        doc_type: str,
    ) -> list[FetchCandidate]:
        template = self._lookup.get(manufacturer.strip().lower())
        if not template:
            self._log.debug(
                "[%s] '%s' not in lookup table; falling through", self.name, manufacturer
            )
            return []

        url = template.format(model=quote(model))
        self._log.debug("[%s] fetching support page %s", self.name, url)

        try:
            html = await fetch_text(self._client, url)
        except Exception as exc:  # unreachable site, timeout, etc.
            self._log.debug("[%s] page fetch failed: %s", self.name, exc)
            return []

        links = _rank_links(_extract_pdf_links(html, url), model, doc_type)
        if not links:
            self._log.debug("[%s] no PDF links found on page", self.name)
            return []

        self._log.debug(
            "[%s] found %d PDF link(s); taking top %d",
            self.name,
            len(links),
            MAX_LOOKUP_CANDIDATES,
        )
        domains = official_domains_for(manufacturer)
        return [
            FetchCandidate(
                url=link,
                doc_type=doc_type,
                strategy=self.name,
                source_detail=url,
                source_tier=source_tier_for(link, domains),
            )
            for link in links[:MAX_LOOKUP_CANDIDATES]
        ]
