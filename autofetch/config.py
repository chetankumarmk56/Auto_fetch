"""Central configuration for the auto-fetch pipeline.

Everything tunable lives here. No other module hardcodes a threshold, timeout,
or endpoint — change behaviour by editing this file only.
"""

from __future__ import annotations

# ─────────────────────────────────────────────────────────────────────────────
# Validation gate — THE knob you'll tune most often.
# A candidate is accepted only if the LLM returns match=True AND both
# manufacturer_confirmed and model_confirmed AND confidence >= this value.
# ─────────────────────────────────────────────────────────────────────────────
CONFIDENCE_THRESHOLD: float = 0.75

# ─────────────────────────────────────────────────────────────────────────────
# HTTP / download limits. Every external call is bounded by these.
# ─────────────────────────────────────────────────────────────────────────────
HTTP_TIMEOUT_SECONDS: float = 20.0        # generic page/search fetches
DOWNLOAD_TIMEOUT_SECONDS: float = 30.0    # PDF downloads (can be larger)
MAX_PDF_BYTES: int = 50 * 1024 * 1024     # 50 MB cap on the FULL PDF (saved after a pass)
# Bytes fetched via an HTTP Range request for the VALIDATION pass only — enough
# to parse the first pages' text. The full PDF is downloaded only AFTER a
# candidate passes validation, so a large file size never blocks validation.
VALIDATION_PREFIX_BYTES: int = 4 * 1024 * 1024   # 4 MB

# ─────────────────────────────────────────────────────────────────────────────
# Candidate discovery / text extraction.
# ─────────────────────────────────────────────────────────────────────────────
MAX_SEARCH_RESULTS: int = 8               # top-N results treated as candidates
MAX_LOOKUP_CANDIDATES: int = 5            # top-N PDF links from a support page
PDF_PAGES_TO_EXTRACT: int = 4             # first N pages fed to the validator
# ^ Kept small for cost, but 4 (not 2) because series/range coverage statements
# (e.g. "GD*640-670 Series") on real multi-model manuals often aren't on the
# first two pages — too few pages made series_range detection flaky run-to-run.
# When those first pages still don't name the model/series, the validator scans
# deeper (up to IDENT_SCAN_MAX_PAGES) for the page that actually lists it.
IDENT_SCAN_MAX_PAGES: int = 25            # how deep to hunt for the model/series page
MAX_EXTRACT_CHARS: int = 10_000           # cap on text sent to the LLM

# ─────────────────────────────────────────────────────────────────────────────
# OpenAI (validation gate).
# ─────────────────────────────────────────────────────────────────────────────
OPENAI_MODEL: str = "gpt-4o"
OPENAI_TIMEOUT_SECONDS: float = 45.0

# ─────────────────────────────────────────────────────────────────────────────
# Warranty-from-manual extraction (Change 2). We scan the ALREADY-downloaded
# manual PDF for a warranty section before falling back to a standalone search.
# We read across the whole manual (up to MAX_PAGES); when the text exceeds the
# char budget we window it AROUND the warranty section (not blindly the tail),
# so a mid-document warranty (e.g. on page 25) is not truncated away.
# ─────────────────────────────────────────────────────────────────────────────
WARRANTY_EXTRACT_MAX_PAGES: int = 80
WARRANTY_EXTRACT_MAX_CHARS: int = 40_000
# Phrases used to locate the warranty section when windowing a long manual.
# Ordered strongest-first; matched case-insensitively (incl. common Spanish).
WARRANTY_ANCHOR_TERMS: tuple[str, ...] = (
    "limited warranty",
    "garantía limitada",
    "garantia limitada",
    "warranty",
    "garantía",
    "garantia",
    "guarantee",
)
# Minimum confidence that a genuine warranty section is present in the manual.
# Independent of the model-match gate (CONFIDENCE_THRESHOLD) — tune separately.
WARRANTY_PRESENCE_THRESHOLD: float = 0.60

# ─────────────────────────────────────────────────────────────────────────────
# SerpAPI (Tier 2). We hit the Google engine and read `organic_results`.
# ─────────────────────────────────────────────────────────────────────────────
SERPAPI_ENDPOINT: str = "https://serpapi.com/search"
SERPAPI_ENGINE: str = "google"

# ─────────────────────────────────────────────────────────────────────────────
# Per-doc-type query phrasing. Multiple phrasings are OR'd into the search query
# so a manual published as a "use and care guide" or "user manual" is still
# found. Add richer synonyms here if recall is poor.
# ─────────────────────────────────────────────────────────────────────────────
DOC_TYPE_QUERY_TERMS: dict[str, tuple[str, ...]] = {
    "manual": (
        "owner's manual",
        "use and care guide",
        "user manual",
        "installation instructions",
    ),
    "warranty": (
        "warranty",
        "limited warranty",
        "warranty information",
    ),
}

# Keywords used to *rank* candidate links/results per doc type (soft signal).
DOC_TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "manual": ("manual", "owner", "installation", "use", "care", "operating"),
    "warranty": ("warranty", "guarantee", "limited warranty", "coverage"),
}

# ─────────────────────────────────────────────────────────────────────────────
# Landing-page following (Fix 1) & provenance fallback (Fix 3).
# ─────────────────────────────────────────────────────────────────────────────
MAX_LANDING_PDF_LINKS: int = 6           # PDF links to follow from one HTML page
MAX_PROVENANCE_SOURCES: int = 5          # model-confirmed sources to try
PROVENANCE_MIN_CONFIDENCE: float = 0.75  # min confidence the linked doc is a real manual
# Phrasings used to find a model-confirmed source (spec sheet / product page).
SPEC_SOURCE_QUERY_TERMS: tuple[str, ...] = (
    "spec sheet",
    "specification sheet",
    "product specifications",
    "dimension guide",
)
# Anchor/link text that identifies an owner's-manual link on a landing page or in
# a spec-sheet's embedded hyperlinks (used to pick the manual among several links).
MANUAL_LINK_HINTS: tuple[str, ...] = (
    "use and care", "use & care", "useandcare", "owner", "owners manual",
    "user manual", "user guide", "manual",
)

# ─────────────────────────────────────────────────────────────────────────────
# Playwright rendering fallback (JS-rendered official pages). A LAST-RESORT tier:
# fires only when a candidate is an official-domain HTML page AND the static
# HTML-follow already failed to extract a validatable PDF from it.
# ─────────────────────────────────────────────────────────────────────────────
PLAYWRIGHT_ENABLED: bool = True
PLAYWRIGHT_TIMEOUT_MS: int = 30_000       # hard cap on a single page render
# Prefer real Chrome (its TLS/HTTP2 fingerprint clears bot-walls like Akamai that
# block bundled headless Chromium); fall back to bundled Chromium if unavailable.
PLAYWRIGHT_CHANNEL: str = "chrome"
# Link text (lowercased) that identifies the manual / warranty download buttons
# on a rendered owner's-center page (English + Spanish).
RENDERED_MANUAL_LINK_TEXT: tuple[str, ...] = (
    "owner", "manual", "use and care", "use & care", "user guide", "manual del usuario",
)
RENDERED_WARRANTY_LINK_TEXT: tuple[str, ...] = ("warranty", "guarantee", "garantía", "garantia")

# ─────────────────────────────────────────────────────────────────────────────
# Filesystem layout (relative to the current working directory).
# ─────────────────────────────────────────────────────────────────────────────
OUTPUT_DIR: str = "output"
CACHE_DIR: str = "cache"
# Bump this whenever the validation logic or result shape changes, so old cache
# entries (which may encode a now-fixed rejection) are auto-invalidated instead
# of silently serving a stale answer. Only `complete` results are cached at all.
CACHE_VERSION: int = 2

# ─────────────────────────────────────────────────────────────────────────────
# Environment variable names for secrets. Read via os.getenv; never hardcoded.
# ─────────────────────────────────────────────────────────────────────────────
ENV_SERPAPI_KEY: str = "SERPAPI_API_KEY"
ENV_OPENAI_KEY: str = "OPENAI_API_KEY"

# ─────────────────────────────────────────────────────────────────────────────
# Manufacturer lookup table (Tier 1).
#
# Maps a lowercased manufacturer name -> a support-site search-URL template.
# `{model}` is substituted (URL-encoded) at runtime. These are illustrative
# stub templates; adjust to the real support-search URLs as you learn them.
#
# TO ADD A MANUFACTURER: add one line here. No other code changes are needed —
# ManufacturerLookupStrategy reads this dict directly.
# ─────────────────────────────────────────────────────────────────────────────
MANUFACTURER_LOOKUP: dict[str, str] = {
    "rheem": "https://www.rheem.com/products/search/?q={model}",
    "carrier": "https://www.carrier.com/residential/en/us/search/?q={model}",
    "bosch": "https://www.bosch-homecomfort.com/us/en/residential/search/?q={model}",
    "ge": "https://www.geappliances.com/search?searchText={model}",
}

# ─────────────────────────────────────────────────────────────────────────────
# Official domain map (official-source-first resolution).
#
# Maps a lowercased manufacturer name -> the official domain(s) that count as
# "official" for that brand. Used to (a) run a domain-scoped search first
# (site:...) and (b) label an accepted result's source_tier as "official".
# Subdomains match automatically (e.g. "samsung.com" also matches
# "image-us.samsung.com"), so listing a base domain is usually enough.
#
# TO ADD A MANUFACTURER: add one line here. No other code changes needed.
# ─────────────────────────────────────────────────────────────────────────────
OFFICIAL_DOMAINS: dict[str, list[str]] = {
    "rheem": ["rheem.com"],
    "carrier": ["carrier.com"],
    "bosch": ["bosch-home.com", "bosch-homecomfort.com"],
    "ge": ["geappliances.com"],
    "ge appliances": ["geappliances.com"],
    "samsung": ["samsung.com", "image-us.samsung.com"],
    "whirlpool": ["whirlpool.com"],
    "kitchenaid": ["kitchenaid.com"],
    "maytag": ["maytag.com"],
    "lg": ["lg.com"],
    # frigidaire.bynder.com is Frigidaire's official document CDN (their owner
    # center links manuals there), so it counts as official for provenance.
    "frigidaire": ["frigidaire.com", "frigidaire.bynder.com"],
    "electrolux": ["electrolux.com", "electroluxappliances.com", "electrolux.bynder.com"],
}

# Friendly display names for common third-party hosts, used ONLY in the
# "served from third-party (…)" fallback note. Unknown hosts fall back to the
# bare hostname. Matched by host suffix.
THIRD_PARTY_NAMES: dict[str, str] = {
    "ifixit.com": "iFixit",
    "manualslib.com": "ManualsLib",
    "manualsonline.com": "ManualsOnline",
    "manua.ls": "Manua.ls",
    "lowes.com": "Lowe's",
    "homedepot.com": "Home Depot",
    "ajmadison.com": "AJ Madison",
}
