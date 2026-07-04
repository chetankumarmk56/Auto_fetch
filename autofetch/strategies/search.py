"""Tier 2: SerpAPI (Google engine) — the main workhorse, official-source-first.

Resolution order expressed as candidate order (the pipeline validates in order
and stops at the first pass):

  (a) scoped OFFICIAL search  — if the manufacturer has mapped official domains,
      run `... (site:brand.com OR site:...)` first; those candidates are official.
  (b) official-domain results from the OPEN web search, then
  (c) the remaining off-domain (third-party) results — iFixit / ManualsLib etc.

Each candidate is tagged with `source_tier`. The API key is injected; without it
the strategy quietly falls through.
"""

from __future__ import annotations

import logging
import re

import httpx

from autofetch.config import (
    DOC_TYPE_QUERY_TERMS,
    MAX_SEARCH_RESULTS,
    OFFICIAL_DOMAINS,
    SERPAPI_ENDPOINT,
    SERPAPI_ENGINE,
)
from autofetch.domains import (
    SOURCE_TIER_OFFICIAL,
    SOURCE_TIER_THIRD_PARTY,
    is_official_url,
)
from autofetch.models import FetchCandidate
from autofetch.strategies.base import FetchStrategy

_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    return _ALNUM_RE.sub("", text.lower())


def _rank_by_model(items: list[dict], model: str) -> list[dict]:
    """Stable-sort results so those naming the model (in URL or title) come first.

    Surfaces likely exact-match documents ahead of generic ones, without
    dropping anything (ties keep the search engine's original order).
    """
    key = _norm(model)
    if not key:
        return items
    return sorted(
        items,
        key=lambda it: key in _norm((it.get("link") or "") + " " + (it.get("title") or "")),
        reverse=True,
    )


class SearchStrategy(FetchStrategy):
    """Finds candidate PDFs via SerpAPI, preferring official domains first."""

    name = "serpapi_search"

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str | None,
        official_domains: dict[str, list[str]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._official = official_domains if official_domains is not None else OFFICIAL_DOMAINS
        self._log = logger or logging.getLogger("autofetch")

    def _build_query(
        self,
        manufacturer: str,
        model: str,
        doc_type: str,
        domains: list[str] | None = None,
    ) -> str:
        terms = DOC_TYPE_QUERY_TERMS.get(doc_type, (doc_type,))
        phrases = " OR ".join(f'"{t}"' for t in terms)
        query = f'{manufacturer} {model} ({phrases}) filetype:pdf'
        if domains:
            sites = " OR ".join(f"site:{d}" for d in domains)
            query = f"{query} ({sites})"
        return query

    async def _search(self, query: str) -> list[dict]:
        """Run one SerpAPI query and return its organic results (or [])."""
        self._log.debug("[%s] query: %s", self.name, query)
        try:
            resp = await self._client.get(
                SERPAPI_ENDPOINT,
                params={
                    "engine": SERPAPI_ENGINE,
                    "q": query,
                    "num": MAX_SEARCH_RESULTS,
                    "api_key": self._api_key,
                },
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # network, auth, rate-limit, bad JSON
            self._log.debug("[%s] search request failed: %s", self.name, exc)
            return []

        if isinstance(payload, dict) and payload.get("error"):
            self._log.debug("[%s] SerpAPI error: %s", self.name, payload["error"])
            return []
        return (payload.get("organic_results") or [])[:MAX_SEARCH_RESULTS]

    async def fetch(
        self,
        manufacturer: str,
        model: str,
        doc_type: str,
    ) -> list[FetchCandidate]:
        if not self._api_key:
            self._log.debug("[%s] no SERPAPI_API_KEY; falling through", self.name)
            return []

        domains = self._official.get(manufacturer.strip().lower(), [])
        candidates: list[FetchCandidate] = []
        seen: set[str] = set()

        def add(item: dict, tier: str, provenance: str) -> None:
            url = item.get("link")
            if not url or url in seen:
                return
            seen.add(url)
            candidates.append(
                FetchCandidate(
                    url=url,
                    doc_type=doc_type,
                    strategy=self.name,
                    source_detail=provenance,
                    title=item.get("title"),
                    source_tier=tier,
                )
            )

        # (a) Scoped official search first, if we know the brand's domains.
        # Model-naming results are ranked ahead of generic ones within each tier.
        if domains:
            scoped_query = self._build_query(manufacturer, model, doc_type, domains)
            for item in _rank_by_model(await self._search(scoped_query), model):
                add(item, SOURCE_TIER_OFFICIAL, f"scoped official: {scoped_query}")
            self._log.debug(
                "[%s] %d official candidate(s) from scoped search", self.name, len(candidates)
            )

        # (b) + (c) Open web search, official-domain results ranked before others.
        open_query = self._build_query(manufacturer, model, doc_type)
        open_results = await self._search(open_query)
        official_open = _rank_by_model(
            [r for r in open_results if is_official_url(r.get("link", ""), domains)], model
        )
        third_party_open = _rank_by_model(
            [r for r in open_results if not is_official_url(r.get("link", ""), domains)], model
        )

        for item in official_open:  # (b)
            add(item, SOURCE_TIER_OFFICIAL, f"open search (official): {open_query}")
        for item in third_party_open:  # (c)
            add(item, SOURCE_TIER_THIRD_PARTY, f"open search: {open_query}")

        self._log.debug(
            "[%s] %d candidate(s) total (official-first order)", self.name, len(candidates)
        )
        return candidates
