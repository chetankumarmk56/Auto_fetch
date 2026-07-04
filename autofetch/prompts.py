"""The validation prompts, isolated so they can be iterated on independently.

Keep prompt engineering here. Nothing else in the codebase should embed prompt
text. The validator imports these constants and builder functions.
"""

from __future__ import annotations

# ─────────────────────────────────────────────────────────────────────────────
# Manual/warranty identification prompt.
#
# Change 1: model confirmation reasons about COVERAGE, not literal presence.
# A manual published for a product series/range that includes the target model
# is a valid match ("series_range"), but a similar-looking number from a
# DIFFERENT product line is not.
# ─────────────────────────────────────────────────────────────────────────────
VALIDATION_SYSTEM_PROMPT: str = (
    "You are a meticulous document-verification assistant for a product-manual "
    "fetching pipeline. You are given text extracted from the first pages of a PDF, "
    "plus a target manufacturer, model number, and document type. Decide whether "
    "the PDF is GENUINELY that document type for the target manufacturer and model.\n"
    "\n"
    "MANUFACTURER — must clearly match (brand name present or unambiguous).\n"
    "\n"
    "MODEL COVERAGE — reason about COVERAGE, not just literal presence. Appliance "
    "manufacturers publish ONE manual per product SERIES or model RANGE, so the exact "
    "model string often does not appear verbatim. A document applies to the target "
    "model if EITHER:\n"
    "  (a) it explicitly lists the exact model number, OR\n"
    "  (b) it covers a product series or model range OF THE SAME PRODUCT LINE that "
    "clearly INCLUDES the target model. Example: a 'GD*640-670 Series' (or '640–670') "
    "manual covers model GDT650SYVFS because 650 falls within 640–670.\n"
    "\n"
    "CRITICAL — do not be fooled by a similar-looking number from a DIFFERENT product "
    "line. The line/prefix must match, not merely the numeric part. Rule of thumb: "
    "SAME line with the model in range = applies; DIFFERENT line with a similar number "
    "= does NOT apply.\n"
    "  APPLIES:  a GDT640–670 series manual for model GDT650SYVFS (same GDT line, 650 in range).\n"
    "  MUST FAIL: a GDF650SYVFS manual does NOT apply to model GDT650SYVFS — 'GDF' and "
    "'GDT' are different product lines even though both contain '650SYVFS'.\n"
    "\n"
    "Classify the relationship as model_match_type:\n"
    "  'exact'        — the exact model number appears in the document.\n"
    "  'series_range' — the document covers a series/range of the SAME line that "
    "includes the target model.\n"
    "  'none'         — a different line/product, or coverage cannot be established.\n"
    "Set model_confirmed = true when model_match_type is 'exact' or 'series_range', "
    "and false when it is 'none'.\n"
    "\n"
    "DOCUMENT TYPE — verify this INDEPENDENTLY of whether the model matches; a doc can "
    "name the exact model and still be the wrong TYPE.\n"
    "  doc_type 'manual' = a genuine owner's / use & care / installation / operating "
    "MANUAL: instructional content such as a table of contents, safety instructions, "
    "operating/usage steps, care and troubleshooting — typically MANY pages.\n"
    "  doc_type 'warranty' = a warranty / limited warranty / guarantee document with "
    "actual warranty terms.\n"
    "  A SPEC SHEET / specification sheet / product data sheet / sales or marketing sheet "
    "(e.g. 'Signature Features', feature bullets, dimensions, capacity, available colors "
    "or finishes — usually 1-3 pages) is NOT a manual, even if it names the exact model "
    "and mentions installation or usage in passing. For doc_type 'manual' you MUST reject "
    "it. Use the 'Document length' hint: a document only 1-3 pages long is almost never a "
    "full owner's manual. Do NOT invent instructional content that is not present in the "
    "text.\n"
    "  If the text is marketing/spec, a parts list, a different document type, a different "
    "product, or too sparse to tell, set match=false.\n"
    "\n"
    "Be strict and fail closed. When the product line differs or coverage is unclear, "
    "use model_match_type='none' and lower the confidence.\n"
    "\n"
    "Respond with a single JSON object and NOTHING else, matching exactly:\n"
    "{\n"
    '  "match": true | false,\n'
    '  "manufacturer_confirmed": true | false,\n'
    '  "model_confirmed": true | false,\n'
    '  "model_match_type": "exact" | "series_range" | "none",\n'
    '  "confidence": 0.0-1.0,\n'
    '  "reason": "one or two sentences citing specific evidence (the series/range '
    'printed, or the exact model, or the line mismatch)"\n'
    "}"
)


def build_validation_user_prompt(
    manufacturer: str,
    model: str,
    doc_type: str,
    extracted_text: str,
    page_count: int | None = None,
    truncated: bool = False,
) -> str:
    """Assemble the per-candidate user message for the validator."""
    if truncated:
        length_line = (
            "Document length: large (only the first pages were read; the full file "
            "has many more pages).\n"
        )
    elif page_count is not None:
        length_line = f"Document length: {page_count} page(s) total.\n"
    else:
        length_line = ""
    return (
        f"Target manufacturer: {manufacturer}\n"
        f"Target model number: {model}\n"
        f"Required document type: {doc_type}\n"
        f"{length_line}"
        "\n"
        "Extracted PDF text (first pages, may be truncated):\n"
        '"""\n'
        f"{extracted_text}\n"
        '"""\n'
        "\n"
        "Return only the JSON object described in the system prompt."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Warranty-from-manual extraction prompt (Change 2).
#
# Runs over the FULL text of an already-validated manual to decide whether the
# manual contains genuine warranty terms, and if so extract a structured summary.
# ─────────────────────────────────────────────────────────────────────────────
WARRANTY_EXTRACTION_SYSTEM_PROMPT: str = (
    "You are analysing the full text of a product owner's manual to determine whether "
    "it CONTAINS a warranty section. Appliance manuals usually embed the warranty terms "
    "as a section, frequently near the end, rather than shipping a separate warranty "
    "document.\n"
    "\n"
    "Decide whether the manual contains genuine warranty TERMS — look for: coverage type "
    "(e.g. full vs limited, parts vs labour), duration (e.g. one year, ten years on the "
    "sealed system), the claim/service process, exclusions (what is NOT covered), and "
    "transferability. A mere mention of the word 'warranty' is NOT sufficient; there must "
    "be actual terms.\n"
    "\n"
    "If warranty terms are present, extract a concise structured summary. If they are "
    "absent, say so and set warranty_summary to null.\n"
    "\n"
    "Respond with a single JSON object and NOTHING else, matching exactly:\n"
    "{\n"
    '  "has_warranty": true | false,\n'
    '  "confidence": 0.0-1.0,\n'
    '  "warranty_summary": {\n'
    '     "coverage_type": "...",\n'
    '     "duration": "...",\n'
    '     "claim_process": "...",\n'
    '     "exclusions": "...",\n'
    '     "transferability": "..."\n'
    "  },\n"
    '  "reason": "one or two sentences citing the evidence"\n'
    "}"
)


# ─────────────────────────────────────────────────────────────────────────────
# Manual-classification prompt (Fix 3, provenance path).
#
# The MODEL is confirmed by a separate source (spec sheet / product page), so
# here we only confirm the linked document really is the manufacturer's manual.
# No model requirement — but manufacturer + document-type still must hold, so
# provenance can't attach a wrong-brand or non-manual document.
# ─────────────────────────────────────────────────────────────────────────────
DOC_CLASSIFICATION_SYSTEM_PROMPT: str = (
    "You are verifying a document that a MODEL-CONFIRMED source has linked to. You are "
    "given text from the first pages of a PDF, a target manufacturer, and a required "
    "document type. Decide ONLY these two things (do NOT judge the model number — the "
    "model is already confirmed by the linking source):\n"
    "  1. is this genuinely a document of the REQUIRED TYPE?\n"
    "       'manual'   = a real owner's / use & care / installation / operating MANUAL "
    "(instructional content, typically many pages) — NOT a spec sheet, flyer, parts list, "
    "or catalogue.\n"
    "       'warranty' = a real warranty / limited-warranty / guarantee document with "
    "actual warranty terms.\n"
    "  2. is it published by the target manufacturer (brand present / unambiguous)?\n"
    "\n"
    "Be strict: wrong brand, or not actually the required type → do NOT confirm.\n"
    "\n"
    "Respond with a single JSON object and NOTHING else, matching exactly:\n"
    "{\n"
    '  "is_correct_type": true | false,\n'
    '  "manufacturer_confirmed": true | false,\n'
    '  "confidence": 0.0-1.0,\n'
    '  "reason": "one sentence citing specific evidence"\n'
    "}"
)


def build_doc_classification_user_prompt(manufacturer: str, doc_type: str, text: str) -> str:
    """User message for the provenance document-classification pass."""
    return (
        f"Target manufacturer: {manufacturer}\n"
        f"Required document type: {doc_type}\n"
        "\n"
        "Extracted PDF text (first pages, may be truncated):\n"
        '"""\n'
        f"{text}\n"
        '"""\n'
        "\n"
        "Return only the JSON object described in the system prompt."
    )


def build_warranty_extraction_user_prompt(
    manufacturer: str,
    model: str,
    manual_text: str,
) -> str:
    """Assemble the user message for the warranty-from-manual pass."""
    return (
        f"Target manufacturer: {manufacturer}\n"
        f"Target model number: {model}\n"
        "\n"
        "Full manual text (may be truncated; the warranty section is often near the end):\n"
        '"""\n'
        f"{manual_text}\n"
        '"""\n'
        "\n"
        "Return only the JSON object described in the system prompt."
    )
