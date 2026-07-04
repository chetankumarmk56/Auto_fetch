#!/usr/bin/env python3
"""Thin CLI wrapper around the portable `autofetch` pipeline.

This file owns everything CLI-specific — argument parsing, .env loading, logging
setup, and output formatting. All real work lives in the `autofetch` package,
which has no dependency on anything here.

Usage:
    python fetch.py --manufacturer "Rheem" --model "XE40M06ST45U1"
    python fetch.py --manufacturer "Carrier" --model "24ACC636A003" --json
    python fetch.py --manufacturer "Bosch" --model "..." --verbose --no-cache
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

from dotenv import load_dotenv

from autofetch import FetchResult, run_pipeline
from autofetch.config import (
    CONFIDENCE_THRESHOLD,
    ENV_OPENAI_KEY,
    ENV_SERPAPI_KEY,
)
from autofetch.models import STATUS_COMPLETE

_LOGGER_NAME = "autofetch"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="fetch.py",
        description=(
            "Find and validate the Owner's Manual and Warranty PDFs for an exact "
            "manufacturer + model."
        ),
    )
    parser.add_argument("--manufacturer", required=True, help='e.g. "Rheem"')
    parser.add_argument("--model", required=True, help='e.g. "XE40M06ST45U1"')
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit a machine-readable JSON result object.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log each tier's attempts and decisions to stderr.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the local cache and always hit the APIs.",
    )
    return parser.parse_args(argv)


def _configure_logging(verbose: bool) -> logging.Logger:
    """Route the package logger to stderr so it never pollutes stdout output."""
    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(logging.DEBUG if verbose else logging.WARNING)
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def _warn_missing_keys(logger: logging.Logger) -> None:
    missing = [name for name in (ENV_SERPAPI_KEY, ENV_OPENAI_KEY) if not os.getenv(name)]
    if missing:
        logger.warning(
            "missing env var(s): %s — affected tiers will degrade to 'failed'. "
            "Copy .env.example to .env and add your keys.",
            ", ".join(missing),
        )


# ── Human-readable rendering ──────────────────────────────────────────────────

def _format_result(result: FetchResult) -> str:
    lines: list[str] = []
    title = result.doc_type.capitalize()
    badge = "✓ COMPLETE" if result.status == STATUS_COMPLETE else "✗ FAILED"
    cached = "  (from cache)" if result.cached else ""
    lines.append(f"── {title} — {badge}{cached}")

    if result.status == STATUS_COMPLETE:
        lines.append(f"   source     : {result.source}")
        if result.source_tier:
            lines.append(f"   source tier: {result.source_tier}")
        if result.note:
            lines.append(f"   note       : {result.note}")
        lines.append(f"   saved to   : {result.local_path}")
        if result.validation is not None:
            v = result.validation
            lines.append(f"   model match: {v.model_match_type}")
            lines.append(
                f"   confidence : {v.confidence:.2f} "
                f"(threshold {CONFIDENCE_THRESHOLD:.2f})"
            )
            lines.append(f"   reason     : {v.reason}")
        if result.provenance:
            lines.append("   provenance : (model confirmed via a linked source)")
            lines.append(f"     model confirmed by: {result.provenance.get('model_confirmed_by')}")
            lines.append(f"     manual pointed to : {result.provenance.get('manual')}")
        if result.warranty_summary:
            lines.append("   warranty   : (extracted from manual)")
            for key, value in result.warranty_summary.items():
                label = str(key).replace("_", " ")
                lines.append(f"     · {label}: {value}")
    else:
        if result.failure_summary:
            lines.append(f"   why        : {result.failure_summary}")
        if result.attempts:
            lines.append(f"   tried {len(result.attempts)} candidate(s):")
            for i, attempt in enumerate(result.attempts, 1):
                where = attempt.url or "(strategy produced no candidate)"
                lines.append(f"     {i}. [{attempt.strategy}] {where}")
                lines.append(f"        → {attempt.reason}")
        else:
            lines.append("   no candidates were produced by any strategy.")
    return "\n".join(lines)


def _format_human(results: dict[str, FetchResult], manufacturer: str, model: str) -> str:
    header = f"Results for {manufacturer} / {model}"
    blocks = [header, "=" * len(header)]
    # Stable, predictable order.
    for doc_type in ("manual", "warranty"):
        if doc_type in results:
            blocks.append(_format_result(results[doc_type]))
    return "\n\n".join(blocks)


def _force_utf8_output() -> None:
    """Ensure stdout/stderr can emit the report glyphs on any platform.

    Windows consoles default to cp1252, which can't encode '✓/──/→' and would
    raise UnicodeEncodeError on print. Reconfiguring to UTF-8 (best-effort)
    fixes this without changing behaviour on already-UTF-8 terminals.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _force_utf8_output()
    load_dotenv()  # CLI owns secret loading; the core just reads os.environ
    logger = _configure_logging(args.verbose)
    _warn_missing_keys(logger)

    results = asyncio.run(
        run_pipeline(
            args.manufacturer,
            args.model,
            use_cache=not args.no_cache,
            logger=logger,
        )
    )

    if args.as_json:
        payload = {
            "manufacturer": args.manufacturer,
            "model": args.model,
            "results": {dt: r.to_dict() for dt, r in results.items()},
        }
        print(json.dumps(payload, indent=2))
    else:
        print(_format_human(results, args.manufacturer, args.model))

    # Exit 0 if both docs resolved, else 1 — handy for scripting/CI.
    all_complete = all(r.status == STATUS_COMPLETE for r in results.values())
    return 0 if all_complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
