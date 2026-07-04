"""Official-vs-third-party domain helpers (official-source-first resolution).

Small, dependency-free utilities shared by the search strategy (to order
official-domain candidates first) and the pipeline (to label an accepted
result's `source_tier` and build the third-party fallback note).
"""

from __future__ import annotations

from urllib.parse import urlparse

from autofetch.config import OFFICIAL_DOMAINS, THIRD_PARTY_NAMES

SOURCE_TIER_OFFICIAL = "official"
SOURCE_TIER_THIRD_PARTY = "third_party"


def official_domains_for(manufacturer: str) -> list[str]:
    """Return the official domains configured for a manufacturer (or [])."""
    return OFFICIAL_DOMAINS.get(manufacturer.strip().lower(), [])


def url_host(url: str) -> str:
    """Lowercased hostname of a URL, or '' if it can't be parsed."""
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def is_official_url(url: str, domains: list[str]) -> bool:
    """True if `url`'s host is one of `domains` (or a subdomain of one)."""
    host = url_host(url)
    if not host:
        return False
    for raw in domains:
        d = raw.lower().lstrip(".")
        if host == d or host.endswith("." + d):
            return True
    return False


def source_tier_for(url: str, domains: list[str]) -> str:
    """Classify a URL as the official or third-party source tier."""
    return SOURCE_TIER_OFFICIAL if is_official_url(url, domains) else SOURCE_TIER_THIRD_PARTY


def third_party_name(url: str) -> str:
    """A friendly name for a third-party host, else the bare hostname."""
    host = url_host(url)
    for suffix, name in THIRD_PARTY_NAMES.items():
        if host == suffix or host.endswith("." + suffix):
            return name
    return host or "unknown source"


def third_party_note(url: str) -> str:
    """The honest fallback note for a third-party result.

    Deliberately says our *search* didn't find it officially — NOT that the
    manufacturer doesn't offer it (they may host it at a URL search missed).
    """
    return f"Not found on official source; served from third-party ({third_party_name(url)})."
