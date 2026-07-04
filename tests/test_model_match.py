#!/usr/bin/env python3
"""Deterministic checks for Change 1 — series-range model matching.

Feeds representative manual text straight to the validator's LLM pass (skipping
download/search) so we can prove three things against target model GDT650SYVFS:

  1. WRONG LINE  — a GDF-series manual must be rejected  -> model_match_type "none"
  2. SERIES RANGE — a GDT 640–670 series manual must pass -> model_match_type "series_range"
  3. EXACT       — a manual naming GDT650SYVFS must pass  -> model_match_type "exact"

Case 1 is the important one: it proves widening the gate to admit series manuals
did NOT also admit similar-but-wrong lines. Uses the live OpenAI API (temperature 0).

Run:  python tests/test_model_match.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# Allow running as a plain script from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

from autofetch.validator import Validator

MANUFACTURER = "GE Appliances"
TARGET_MODEL = "GDT650SYVFS"

# 1. Different product line (GDF), similar number — must NOT apply to GDT650SYVFS.
GDF_WRONG_LINE = """
GE Appliances
Owner's Manual and Installation Instructions
Built-In Dishwasher

MODELS: GDF630PSMSS, GDF640HSMSS, GDF650SYVFS, GDF670SGVWW

Consumer Support — GEAppliances.com
Write down the model and serial numbers before installing.
Your GDF-series dishwasher features a dedicated silverware basket ...
"""

# 2. Same line (GDT), covers 640–670 as a series — exact model NOT printed.
GDT_SERIES_RANGE = """
GE Appliances
Owner's Manual — Built-In Dishwasher
GDT Series

This manual covers the GDT640 through GDT670 series
(models GDT645SYNFS, GDT665SYNFS, GDT670SGVWW and related GDT640–670
configurations). Keep these instructions for future reference.
"""

# 3. Exact model named on the cover.
GDT_EXACT = """
GE Appliances
Built-In Dishwasher
Owner's Manual & Installation Instructions

Model: GDT650SYVFS

Thank you for making GE Appliances a part of your home.
"""


async def main() -> int:
    load_dotenv()
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        print("SKIP: OPENAI_API_KEY not set — cannot run live prompt checks.")
        return 2

    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=key)
    validator = Validator(client)

    cases = [
        ("wrong-line (GDF)", GDF_WRONG_LINE, "none", False),
        ("series-range (GDT 640-670)", GDT_SERIES_RANGE, "series_range", True),
        ("exact (GDT650SYVFS)", GDT_EXACT, "exact", True),
    ]

    failures = 0
    try:
        for label, text, expect_type, expect_accept in cases:
            v = await validator._call_llm(MANUFACTURER, TARGET_MODEL, "manual", text)
            ok = (v.model_match_type == expect_type) and (v.accepted == expect_accept)
            failures += 0 if ok else 1
            print(f"\n[{ 'PASS' if ok else 'FAIL' }] {label}")
            print(f"    model_match_type = {v.model_match_type!r} (expected {expect_type!r})")
            print(f"    accepted         = {v.accepted} (expected {expect_accept})")
            print(f"    manufacturer_confirmed={v.manufacturer_confirmed} "
                  f"model_confirmed={v.model_confirmed} confidence={v.confidence:.2f}")
            print(f"    reason           = {v.reason}")
    finally:
        await client.close()

    print("\n" + ("ALL CHECKS PASSED" if failures == 0 else f"{failures} CHECK(S) FAILED"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
