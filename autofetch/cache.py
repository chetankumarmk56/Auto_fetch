"""Filesystem cache for pipeline results.

Keyed by `manufacturer|model|doc_type`. Stores each result as a JSON file so
repeat runs of the same model don't re-hit the search / OpenAI APIs. Bypassed
with `--no-cache` at the CLI (which simply doesn't call load/save).
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from autofetch.config import CACHE_VERSION
from autofetch.models import STATUS_COMPLETE, FetchResult

_log = logging.getLogger("autofetch")

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def cache_key(manufacturer: str, model: str, doc_type: str) -> str:
    """The logical key. Normalised so 'Rheem' and 'rheem ' collide as intended."""
    return f"{manufacturer.strip().lower()}|{model.strip().lower()}|{doc_type}"


def _slug(text: str) -> str:
    return _SLUG_RE.sub("_", text.strip().lower()).strip("_")


def _cache_file(cache_dir: Path, manufacturer: str, model: str, doc_type: str) -> Path:
    name = f"{_slug(manufacturer)}__{_slug(model)}__{_slug(doc_type)}.json"
    return cache_dir / name


def load(
    cache_dir: Path,
    manufacturer: str,
    model: str,
    doc_type: str,
) -> FetchResult | None:
    """Return a cached FetchResult, or None on miss / unreadable file."""
    path = _cache_file(cache_dir, manufacturer, model, doc_type)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # Version gate: a cache written by older validation logic (e.g. before
        # series-range matching) must NOT be served — treat it as a miss so the
        # current gate re-evaluates instead of replaying a stale rejection.
        if data.get("_cache_version") != CACHE_VERSION:
            _log.debug("ignoring stale cache (version mismatch) %s", path)
            return None
        result = FetchResult.from_dict(data)
        result.cached = True
        return result
    except Exception as exc:  # corrupt/partial cache should never crash a run
        _log.debug("ignoring unreadable cache file %s: %s", path, exc)
        return None


def save(cache_dir: Path, manufacturer: str, model: str, result: FetchResult) -> None:
    """Persist a result. Best-effort: a write failure is logged, not raised.

    Only `complete` results are cached. A `failed` result is never cached, so a
    later run (with an improved gate, or after transient API/network issues) is
    always retried rather than being pinned to a stale "no".
    """
    if result.status != STATUS_COMPLETE:
        _log.debug("not caching %s result (status=%s)", result.doc_type, result.status)
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_file(cache_dir, manufacturer, model, result.doc_type)
    try:
        # Don't let the transient `cached` flag leak into stored data.
        payload = result.to_dict()
        payload["cached"] = False
        payload["_cache_version"] = CACHE_VERSION
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as exc:
        _log.debug("failed to write cache file %s: %s", path, exc)
