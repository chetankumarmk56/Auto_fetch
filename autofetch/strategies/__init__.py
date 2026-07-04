"""Strategy tier registry.

`build_strategies` returns the strategies in execution order. Adding a Tier 3
is a one-line append here (plus the new module) — the pipeline iterates this
list blindly and stops at the first candidate that passes validation.
"""

from __future__ import annotations

import logging

import httpx

from autofetch.strategies.base import FetchStrategy
from autofetch.strategies.manufacturer_lookup import ManufacturerLookupStrategy
from autofetch.strategies.search import SearchStrategy

__all__ = [
    "FetchStrategy",
    "ManufacturerLookupStrategy",
    "SearchStrategy",
    "build_strategies",
]


def build_strategies(
    client: httpx.AsyncClient,
    serpapi_api_key: str | None,
    logger: logging.Logger | None = None,
) -> list[FetchStrategy]:
    """Construct the ordered strategy chain for a run."""
    return [
        ManufacturerLookupStrategy(client, logger=logger),
        SearchStrategy(client, api_key=serpapi_api_key, logger=logger),
    ]
