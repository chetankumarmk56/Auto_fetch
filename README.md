# autofetch — Manual & Warranty Auto-Fetch Harness

A standalone CLI proof-of-concept that, given a **manufacturer** and **model
number**, tries to find the correct **Owner's Manual** and **Warranty** PDFs for
that exact product, *validates* that what it found genuinely matches, and prints
a structured result telling you what it found, where, and with what confidence.

The design goal is portability: the `autofetch/` package has **zero CLI
dependencies** and is meant to be lifted into a larger codebase as-is. `fetch.py`
is a thin wrapper.

---

## How it works

For each doc type (`manual`, `warranty`), a **tiered strategy chain** runs in
order and stops at the first candidate that passes the validation gate:

1. **`ManufacturerLookupStrategy`** — looks the manufacturer up in a table
   (`config.MANUFACTURER_LOOKUP`), builds its support-site search URL, scrapes
   candidate PDF links, and ranks them by relevance. Falls through if the
   manufacturer isn't in the table.
2. **`SearchStrategy`** — the workhorse (**SerpAPI** / Google). For recall it OR's
   several doc phrasings into one query (a manual may be published as an *"owner's
   manual"*, *"use and care guide"*, *"user manual"*, or *"installation
   instructions"*) with `filetype:pdf`. It is **official-source-first**: candidates
   are ordered (a) a domain-scoped search (`site:brand.com`) if the manufacturer
   has mapped official domains, then (b) official-domain results from the open web,
   then (c) third-party results (iFixit, ManualsLib, …). Within each tier, results
   whose URL/title name the model rank first (surfacing exact matches). The pipeline
   validates in that order and stops at the first pass — official is *preferred*,
   third-party is a real fallback.

Every accepted result is labelled with **`source_tier`** — `"official"` if the
accepted PDF's URL is on a mapped official domain, else `"third_party"` (with an
honest `note`: *"Not found on official source; served from third-party (iFixit)."*
— i.e. our search didn't find it officially, not that the maker doesn't offer it).
A document is **never** failed just for being off-domain; `failed` still means
"no valid document found anywhere".

Every candidate must clear the **validation gate** before it's accepted:

- Fetch only a small prefix of the PDF (HTTP Range) for validation, so file size
  never blocks a candidate; the full PDF (cap 50 MB) is downloaded only after it
  passes. Falls back to a full capped download if the prefix isn't parseable.
- Extract text from the first few pages with `pypdf`; if they don't name the model
  or its series stem, scan deeper for the page that actually lists the covered
  models (many multi-model manuals print the model list a few pages in).
- Ask **OpenAI `gpt-4o`** whether the document is genuinely the requested type
  for the exact manufacturer **and** model, returning strict JSON — including a
  `model_match_type` of `"exact"`, `"series_range"`, or `"none"`.
- **Accept only if** `match == true` **and** `manufacturer_confirmed` **and**
  `model_confirmed` **and** `confidence >= 0.75`. Anything else is rejected and
  the next candidate is tried. **A wrong document fails closed** — it is never
  attached on a weak match.

The manual is resolved **first**; the warranty is then extracted from that same
manual PDF when possible (its terms are usually a section inside the manual),
falling back to a standalone warranty search only if the manual has none.
Validated PDFs are saved under `./output/`. Only **complete** results are cached
under `./cache/` (a `failed` result is never cached, so an improved run retries).

---

## Setup

Requires **Python 3.10+**.

```bash
# 1. (recommended) create a virtual environment
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

# 2. install dependencies
pip install -r requirements.txt

# 2b. (optional) enable the Playwright rendering fallback for JS-rendered
#     official pages (e.g. Whirlpool). Prefers your system Chrome; installs a
#     bundled Chromium as a backup. Skip if you don't need it — the static path
#     still resolves most manufacturers, and the tier degrades cleanly if absent.
python -m playwright install chromium

# 3. configure secrets
cp .env.example .env      # Windows: copy .env.example .env
#   then edit .env and paste in your real keys
```

### Environment variables

Read from `.env` via `python-dotenv` (never hardcoded):

| Variable          | Used by                     | Required for                    |
|-------------------|-----------------------------|---------------------------------|
| `SERPAPI_API_KEY` | `SearchStrategy` (Tier 2)   | Web search candidates           |
| `OPENAI_API_KEY`  | Validation gate (`gpt-4o`)  | Accepting **any** candidate     |

If a key is missing the run doesn't crash — the affected tier degrades and the
doc type resolves to `failed`. (Without `OPENAI_API_KEY` nothing can be
validated, so everything fails closed by design.)

---

## Usage

```bash
python fetch.py --manufacturer "Rheem" --model "XE40M06ST45U1"
python fetch.py --manufacturer "Carrier" --model "24ACC636A003" --json
python fetch.py --manufacturer "Bosch" --model "..." --verbose --no-cache
```

| Flag            | Effect                                                        |
|-----------------|---------------------------------------------------------------|
| `--manufacturer`| (required) e.g. `"Rheem"`                                     |
| `--model`       | (required) e.g. `"XE40M06ST45U1"`                             |
| `--json`        | Emit a machine-readable JSON result object instead of text.   |
| `--verbose`     | Log each tier's attempts and decisions to **stderr**.         |
| `--no-cache`    | Bypass the cache and always hit the APIs.                     |

Exit code is `0` only if **both** documents resolved to `complete`, else `1`.

### The result object (per doc type)

```jsonc
{
  "status": "complete",              // or "failed"
  "doc_type": "manual",
  "source": "serpapi_search: https://…/manual.pdf",
  "local_path": "output/rheem__xe40m06st45u1__manual.pdf",
  "validation": {                     // the full JSON from the LLM
    "match": true,
    "manufacturer_confirmed": true,
    "model_confirmed": true,
    "confidence": 0.93,
    "reason": "Cover page reads 'Rheem XE40M06ST45U1 Use & Care Manual'."
  },
  "attempts": [                       // every candidate tried and why it was rejected
    { "strategy": "serpapi_search", "url": "…/wrong.pdf",
      "accepted": false, "reason": "model not confirmed (confidence=0.40): …" }
  ]
}
```

---

## Extending & tuning

### Add a manufacturer to the lookup table

Edit **one dict** in [`autofetch/config.py`](autofetch/config.py) — no other code
changes needed:

```python
MANUFACTURER_LOOKUP: dict[str, str] = {
    "rheem":   "https://www.rheem.com/products/search/?q={model}",
    "carrier": "https://www.carrier.com/residential/en/us/search/?q={model}",
    # add your entry — key is lowercase; {model} is URL-encoded at runtime:
    "trane":   "https://www.trane.com/residential/en/search/?q={model}",
}
```

The key is matched case-insensitively; `{model}` is substituted (URL-encoded).

### Add a manufacturer's official domain(s)

For official-source-first resolution, add the brand's official domain(s) to
**`OFFICIAL_DOMAINS`** in [`autofetch/config.py`](autofetch/config.py) — one line,
no other changes:

```python
OFFICIAL_DOMAINS: dict[str, list[str]] = {
    "samsung": ["samsung.com", "image-us.samsung.com"],
    "ge appliances": ["geappliances.com"],
    # add your entry (lowercase key; subdomains match automatically):
    "trane": ["trane.com"],
}
```

This drives both the scoped `site:` search and the `source_tier` label. Subdomains
match automatically, so a base domain (`samsung.com`) usually suffices. Optionally
add a friendly host name to `THIRD_PARTY_NAMES` for nicer fallback notes.

### Tune the confidence threshold

Change the named constant at the top of
[`autofetch/config.py`](autofetch/config.py):

```python
CONFIDENCE_THRESHOLD: float = 0.75   # raise to be stricter, lower to be laxer
```

Other knobs in the same file: `MAX_PDF_BYTES` (full-download cap),
`VALIDATION_PREFIX_BYTES` (bytes fetched for the validation pass),
`HTTP_TIMEOUT_SECONDS`,
`DOWNLOAD_TIMEOUT_SECONDS`, `MAX_SEARCH_RESULTS`, `PDF_PAGES_TO_EXTRACT`,
`OPENAI_MODEL`, and the per-doc-type query phrasing.

### Iterate on the validation prompt

The prompt lives alone in [`autofetch/prompts.py`](autofetch/prompts.py) so you
can tweak it without touching pipeline logic.

### Add a new strategy tier

1. Subclass `FetchStrategy` in a new module under `autofetch/strategies/`.
2. Implement `async def fetch(self, manufacturer, model, doc_type) -> list[FetchCandidate]`
   (return `[]` to fall through).
3. Append it to the chain in
   [`autofetch/strategies/__init__.py`](autofetch/strategies/__init__.py).

---

## Project layout

```
fetch.py                         # thin CLI wrapper (argparse, output formatting)
requirements.txt
.env.example
autofetch/                       # portable core — zero CLI deps
├── config.py                    # ALL tunable constants + manufacturer table
├── models.py                    # FetchCandidate, ValidationResult, Attempt, FetchResult
├── prompts.py                   # validation prompt (isolated)
├── http_client.py               # httpx client + size-capped PDF download
├── validator.py                 # download → extract → gpt-4o → fail-closed gate
├── cache.py                     # JSON result cache
├── pipeline.py                  # orchestrator + asyncio.gather(manual, warranty)
└── strategies/
    ├── base.py                  # FetchStrategy ABC
    ├── manufacturer_lookup.py   # Tier 1
    └── search.py                # Tier 2 (SerpAPI)
output/                          # validated PDFs (gitignored, created at runtime)
cache/                           # cached results (gitignored, created at runtime)
```

---

## Notes & design decisions

- **Fail-closed everywhere.** Every external call (search, download, OpenAI) is
  wrapped with timeouts and try/except; a single failure degrades to the next
  tier or a clean `failed` status — it never crashes the run.
- **Strategy interface returns a list.** The spec sketches
  `fetch(...) -> FetchCandidate | None`; because the search tier surfaces several
  candidates that the gate must try in order, `fetch` returns an ordered
  `list[FetchCandidate]` (empty list == the spec's `None` fall-through). This
  keeps validation centralised in the pipeline. See the note in `strategies/base.py`.
- **Caching stores both outcomes.** `complete` *and* `failed` results are cached
  so repeat runs don't re-hit the APIs; use `--no-cache` to force a fresh run
  (e.g. after a transient API outage).
- The `MANUFACTURER_LOOKUP` URLs are **illustrative stubs** — swap in the real
  support-search URLs as you confirm them.
```
