"""The validation gate — the most important part of the system.

Given a candidate, this module:
  1. fetches only a small prefix of the PDF (HTTP Range) for the validation pass,
     falling back to a full capped download if the prefix isn't parseable — so a
     large file size never blocks validation,
  2. extracts text from the first pages with pypdf,
  3. asks gpt-4o whether it's genuinely the requested doc for the exact
     manufacturer + model, demanding strict JSON,
  4. applies the fail-closed acceptance rule, and only then downloads the FULL
     PDF (once) so it can be saved.

It has ZERO CLI dependencies and takes its OpenAI client by injection, so it is
portable and unit-testable with a stub client.
"""

from __future__ import annotations

import io
import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from pypdf import PdfReader

from autofetch.config import (
    IDENT_SCAN_MAX_PAGES,
    MAX_EXTRACT_CHARS,
    OPENAI_MODEL,
    OPENAI_TIMEOUT_SECONDS,
    PDF_PAGES_TO_EXTRACT,
    PROVENANCE_MIN_CONFIDENCE,
    VALIDATION_PREFIX_BYTES,
    WARRANTY_ANCHOR_TERMS,
    WARRANTY_EXTRACT_MAX_CHARS,
    WARRANTY_EXTRACT_MAX_PAGES,
)

_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_STEM_RE = re.compile(r"^[a-z]+[0-9]+")


def _norm_alnum(text: str) -> str:
    """Lowercase, strip non-alphanumerics — for robust model/series matching."""
    return _ALNUM_RE.sub("", text.lower())


def _model_stem(model: str) -> str:
    """The leading letters+digits 'series stem' of a model.

    e.g. 'KDTM404KPS' -> 'kdtm404', 'GDT650SYVFS' -> 'gdt650'. Lets us find the
    page that lists a SERIES (e.g. 'KDTM404E') even when the exact suffix differs.
    """
    normalized = _norm_alnum(model)
    match = _STEM_RE.match(normalized)
    return match.group(0) if match else normalized
from autofetch.http_client import (
    DownloadError,
    NotPdfError,
    download_pdf,
    download_pdf_prefix,
)
from autofetch.models import FetchCandidate, ValidationResult
from autofetch.prompts import (
    DOC_CLASSIFICATION_SYSTEM_PROMPT,
    VALIDATION_SYSTEM_PROMPT,
    WARRANTY_EXTRACTION_SYSTEM_PROMPT,
    build_doc_classification_user_prompt,
    build_validation_user_prompt,
    build_warranty_extraction_user_prompt,
)

if TYPE_CHECKING:  # imported only for typing; validator never constructs it
    from openai import AsyncOpenAI


@dataclass
class ValidationOutcome:
    """Result of validating one candidate.

    `pdf_bytes` is carried so the caller can persist an accepted PDF without a
    second download. It is populated whenever the download succeeded, regardless
    of the final verdict.
    """

    accepted: bool
    reason: str
    validation: ValidationResult | None = None
    pdf_bytes: bytes | None = None
    # Set when the candidate URL served HTML instead of a PDF — a signal to the
    # pipeline to follow the page's links to the real manual PDF (Fix 1).
    landing_page_url: str | None = None


@dataclass
class DocumentClassification:
    """Verdict on whether a document is a genuine {doc_type} for a manufacturer.

    Used by the provenance paths (Fix 3 / rendered-page tier) where the MODEL is
    confirmed elsewhere, so we only need to confirm the linked doc really is that
    manufacturer's document of the required type.
    """

    is_correct_type: bool
    manufacturer_confirmed: bool
    confidence: float
    reason: str
    pdf_bytes: bytes | None = None


@dataclass
class WarrantyExtraction:
    """Result of scanning an already-downloaded manual for warranty terms."""

    has_warranty: bool
    confidence: float
    reason: str
    summary: dict[str, Any] | None = None


class Validator:
    """Downloads, extracts, and LLM-validates candidate PDFs."""

    def __init__(
        self,
        openai_client: "AsyncOpenAI | None",
        logger: logging.Logger | None = None,
    ) -> None:
        self._openai = openai_client
        self._log = logger or logging.getLogger("autofetch")

    async def validate(
        self,
        client: httpx.AsyncClient,
        candidate: FetchCandidate,
        manufacturer: str,
        model: str,
    ) -> ValidationOutcome:
        """Run the full gate for a single candidate. Never raises.

        Download strategy (so file size never blocks validation):
          1. fetch only a small prefix (HTTP Range) and try to parse its text,
          2. if the prefix yields no text (non-linearised PDF / Range ignored),
             fall back to a full, size-capped download for the validation pass,
          3. validate with the LLM,
          4. only AFTER a candidate passes do we ensure the FULL PDF is in hand
             (downloading it now if we validated on a prefix) so it can be saved.
        """
        # 1. Fetch a small prefix for the validation pass ------------------
        prefix: bytes | None = None
        try:
            prefix = await download_pdf_prefix(client, candidate.url)
        except NotPdfError:
            # Served HTML, not a PDF — likely a landing page. Signal the pipeline
            # to follow its links to the real manual PDF (Fix 1) rather than fail.
            self._log.debug("non-PDF candidate (landing page?): %s", candidate.url)
            return ValidationOutcome(
                accepted=False,
                reason="non-PDF response (HTML landing page?)",
                landing_page_url=candidate.url,
            )
        except DownloadError as exc:  # transport error — try a full download below
            self._log.debug("prefix fetch rejected %s: %s", candidate.url, exc)
        except Exception as exc:  # defensive: anything unexpected degrades cleanly
            self._log.debug("prefix fetch error %s: %s", candidate.url, exc)

        text = (
            self._extract_identification_text(prefix, model) if prefix is not None else ""
        )

        # 2. Fall back to a full (capped) download if the prefix had no text.
        full_bytes: bytes | None = None
        if not text.strip():
            try:
                full_bytes = await download_pdf(client, candidate.url)
            except NotPdfError:
                return ValidationOutcome(
                    accepted=False,
                    reason="non-PDF response (HTML landing page?)",
                    landing_page_url=candidate.url,
                )
            except DownloadError as exc:
                self._log.debug("download rejected %s: %s", candidate.url, exc)
                return ValidationOutcome(accepted=False, reason=f"download failed: {exc}")
            except Exception as exc:
                self._log.debug("download error %s: %s", candidate.url, exc)
                return ValidationOutcome(accepted=False, reason=f"download error: {exc!s}")

            text = self._extract_identification_text(full_bytes, model)
            if not text.strip():
                return ValidationOutcome(
                    accepted=False,
                    reason="no extractable text (scanned/image-only PDF?)",
                    pdf_bytes=full_bytes,
                )

        # 3. LLM validation ------------------------------------------------
        if self._openai is None:
            return ValidationOutcome(
                accepted=False,
                reason="OpenAI client unavailable (missing OPENAI_API_KEY)",
                pdf_bytes=full_bytes,
            )

        # Doc-type signal: page count. A 2-page marketing/spec sheet is not a
        # 200-page owner's manual. Reliable when we hold the whole file; when only
        # a prefix of a large file was read, the true count is unknown-but-large.
        id_bytes = full_bytes if full_bytes is not None else prefix
        truncated = (
            full_bytes is None
            and prefix is not None
            and len(prefix) >= VALIDATION_PREFIX_BYTES
        )
        page_count = None if truncated else (self._pdf_page_count(id_bytes) if id_bytes else None)

        try:
            validation = await self._call_llm(
                manufacturer, model, candidate.doc_type, text, page_count, truncated
            )
        except Exception as exc:  # network/parse/etc — degrade to rejection
            self._log.debug("validation error %s: %s", candidate.url, exc)
            return ValidationOutcome(
                accepted=False,
                reason=f"validation error: {exc!s}",
                pdf_bytes=full_bytes,
            )

        # 4. Apply the fail-closed acceptance rule -------------------------
        if not validation.accepted:
            return ValidationOutcome(
                accepted=False,
                reason=_rejection_reason(validation),
                validation=validation,
                pdf_bytes=full_bytes,
            )

        # Passed — make sure we hold the FULL PDF before declaring success, so the
        # pipeline can persist a complete file (the prefix is truncated).
        if full_bytes is None:
            try:
                full_bytes = await download_pdf(client, candidate.url)
            except Exception as exc:  # validated, but couldn't retrieve the full file
                self._log.debug("full download after pass failed %s: %s", candidate.url, exc)
                return ValidationOutcome(
                    accepted=False,
                    reason=f"validated but full download failed: {exc!s}",
                    validation=validation,
                )

        return ValidationOutcome(
            accepted=True,
            reason=validation.reason or "validated",
            validation=validation,
            pdf_bytes=full_bytes,
        )

    async def extract_warranty_from_manual(
        self,
        pdf_bytes: bytes,
        manufacturer: str,
        model: str,
    ) -> WarrantyExtraction:
        """Scan an already-downloaded manual for a warranty section (Change 2).

        Reuses the manual PDF bytes we already have — no re-fetch, no re-search.
        Never raises; any failure degrades to has_warranty=False.
        """
        if self._openai is None:
            return WarrantyExtraction(
                has_warranty=False,
                confidence=0.0,
                reason="OpenAI client unavailable (missing OPENAI_API_KEY)",
            )

        text = self._extract_text_full(pdf_bytes)
        if not text.strip():
            return WarrantyExtraction(
                has_warranty=False,
                confidence=0.0,
                reason="no extractable text from manual",
            )

        try:
            response = await self._openai.chat.completions.create(
                model=OPENAI_MODEL,
                temperature=0,
                timeout=OPENAI_TIMEOUT_SECONDS,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": WARRANTY_EXTRACTION_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": build_warranty_extraction_user_prompt(
                            manufacturer, model, text
                        ),
                    },
                ],
            )
            data: dict[str, Any] = json.loads(response.choices[0].message.content or "{}")
        except Exception as exc:  # network/parse/etc — degrade cleanly
            self._log.debug("warranty extraction error: %s", exc)
            return WarrantyExtraction(
                has_warranty=False,
                confidence=0.0,
                reason=f"warranty extraction error: {exc!s}",
            )

        has_warranty = bool(data.get("has_warranty", False))
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        summary = data.get("warranty_summary")
        if summary is not None and not isinstance(summary, dict):
            summary = {"text": str(summary)}
        return WarrantyExtraction(
            has_warranty=has_warranty,
            confidence=confidence,
            reason=str(data.get("reason", "")),
            summary=summary if has_warranty else None,
        )

    async def classify_document(
        self,
        client: httpx.AsyncClient,
        url: str,
        manufacturer: str,
        doc_type: str,
    ) -> DocumentClassification:
        """Confirm a linked doc is a genuine {doc_type} for the manufacturer (no model).

        Used by the provenance paths (Fix 3 / rendered-page tier): the model is
        already confirmed by the source that pointed here, so we only guard against
        attaching a wrong-brand or wrong-type document. Never raises.
        """
        try:
            pdf_bytes = await download_pdf(client, url)
        except NotPdfError:
            return DocumentClassification(False, False, 0.0, "referenced link is not a PDF")
        except DownloadError as exc:
            return DocumentClassification(False, False, 0.0, f"download failed: {exc}")
        except Exception as exc:
            return DocumentClassification(False, False, 0.0, f"download error: {exc!s}")

        text = self._extract_identification_text(pdf_bytes, "")  # "" => first pages only
        if not text.strip():
            return DocumentClassification(False, False, 0.0, "no extractable text", pdf_bytes)
        if self._openai is None:
            return DocumentClassification(
                False, False, 0.0, "OpenAI client unavailable", pdf_bytes
            )

        try:
            response = await self._openai.chat.completions.create(
                model=OPENAI_MODEL,
                temperature=0,
                timeout=OPENAI_TIMEOUT_SECONDS,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": DOC_CLASSIFICATION_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": build_doc_classification_user_prompt(
                            manufacturer, doc_type, text
                        ),
                    },
                ],
            )
            data: dict[str, Any] = json.loads(response.choices[0].message.content or "{}")
        except Exception as exc:
            self._log.debug("document classification error: %s", exc)
            return DocumentClassification(
                False, False, 0.0, f"classification error: {exc!s}", pdf_bytes
            )

        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        return DocumentClassification(
            is_correct_type=bool(data.get("is_correct_type", False)),
            manufacturer_confirmed=bool(data.get("manufacturer_confirmed", False)),
            confidence=confidence,
            reason=str(data.get("reason", "")),
            pdf_bytes=pdf_bytes,
        )

    # ── internals ────────────────────────────────────────────────────────

    def _open_reader(self, pdf_bytes: bytes) -> "PdfReader | None":
        """Open a (possibly truncated) PDF leniently; None on failure."""
        try:
            return PdfReader(io.BytesIO(pdf_bytes), strict=False)
        except Exception as exc:
            self._log.debug("pypdf could not open PDF: %s", exc)
            return None

    @staticmethod
    def _page_text(page) -> str:
        try:
            return page.extract_text() or ""
        except Exception:
            return ""

    def _pdf_page_count(self, pdf_bytes: bytes) -> int | None:
        """Best-effort page count; None if it can't be determined."""
        reader = self._open_reader(pdf_bytes)
        if reader is None:
            return None
        try:
            return len(reader.pages)
        except Exception:
            return None

    def _extract_identification_text(self, pdf_bytes: bytes, model: str) -> str:
        """Text used to confirm the manufacturer + model/series.

        Reads the first PDF_PAGES_TO_EXTRACT pages. If NEITHER the exact model
        nor its series stem appears there, scans deeper (up to IDENT_SCAN_MAX_PAGES)
        for the page that actually lists the model/series — many multi-model
        manuals print their covered-model list several pages in, or on the back
        cover — and appends it. This is what lets a genuinely-correct manual pass
        as exact/series_range instead of being falsely rejected. Tolerant of a
        truncated Range-fetched prefix; returns '' on any failure.
        """
        reader = self._open_reader(pdf_bytes)
        if reader is None:
            return ""
        try:
            pages = list(reader.pages)
        except Exception as exc:  # truncated prefix / broken xref
            self._log.debug("could not access pages (truncated PDF?): %s", exc)
            return ""

        head_text = "\n".join(self._page_text(p) for p in pages[:PDF_PAGES_TO_EXTRACT])

        model_key = _norm_alnum(model)
        stem = _model_stem(model)
        norm_head = _norm_alnum(head_text)

        extra_text = ""
        if model_key and model_key not in norm_head and stem not in norm_head:
            for page in pages[PDF_PAGES_TO_EXTRACT:IDENT_SCAN_MAX_PAGES]:
                page_text = self._page_text(page)
                norm_page = _norm_alnum(page_text)
                if model_key in norm_page or (stem and stem in norm_page):
                    self._log.debug("found model/series page deeper in the document")
                    extra_text = page_text
                    break

        combined = f"{head_text}\n{extra_text}" if extra_text else head_text
        return combined[:MAX_EXTRACT_CHARS]

    def _extract_text_full(self, pdf_bytes: bytes) -> str:
        """Pull text from across the whole manual for warranty scanning.

        Reads up to WARRANTY_EXTRACT_MAX_PAGES pages. If the concatenated text
        fits the char budget it is returned whole. If not, we WINDOW around the
        warranty section (located by keyword) rather than blindly keeping the
        tail — so a warranty printed mid-document (e.g. on page 25) is included.
        Returns '' on any failure.
        """
        try:
            reader = PdfReader(io.BytesIO(pdf_bytes))
        except Exception as exc:
            self._log.debug("pypdf could not open manual PDF: %s", exc)
            return ""

        parts: list[str] = []
        for page in reader.pages[:WARRANTY_EXTRACT_MAX_PAGES]:
            try:
                parts.append(page.extract_text() or "")
            except Exception as exc:
                self._log.debug("page extract failed: %s", exc)
        text = "\n".join(parts)

        if len(text) <= WARRANTY_EXTRACT_MAX_CHARS:
            return text

        # Over budget: centre the window on the warranty section. Use the LAST
        # occurrence of the strongest keyword present — the real section, not a
        # table-of-contents cross-reference near the front.
        low = text.lower()
        anchor = -1
        for term in WARRANTY_ANCHOR_TERMS:
            hit = low.rfind(term)
            if hit != -1:
                anchor = hit
                break
        if anchor == -1:
            # No warranty signal anywhere — head is as good as anything.
            return text[:WARRANTY_EXTRACT_MAX_CHARS]

        # Keep most of the budget BEFORE the anchor (section body precedes the
        # last mention) plus some after, clamped to the text bounds.
        after = 6_000
        start = max(0, anchor - (WARRANTY_EXTRACT_MAX_CHARS - after))
        return text[start:start + WARRANTY_EXTRACT_MAX_CHARS]

    async def _call_llm(
        self,
        manufacturer: str,
        model: str,
        doc_type: str,
        text: str,
        page_count: int | None = None,
        truncated: bool = False,
    ) -> ValidationResult:
        """Call gpt-4o and parse the strict-JSON verdict."""
        assert self._openai is not None  # guarded by caller
        response = await self._openai.chat.completions.create(
            model=OPENAI_MODEL,
            temperature=0,
            timeout=OPENAI_TIMEOUT_SECONDS,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": VALIDATION_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": build_validation_user_prompt(
                        manufacturer, model, doc_type, text, page_count, truncated
                    ),
                },
            ],
        )
        content = response.choices[0].message.content or "{}"
        data: dict[str, Any] = json.loads(content)
        return ValidationResult.from_dict(data)


def _rejection_reason(v: ValidationResult) -> str:
    """Human-friendly explanation of which condition failed."""
    if not v.match:
        return f"LLM rejected (match=false, confidence={v.confidence:.2f}): {v.reason}"
    if not v.manufacturer_confirmed:
        return f"manufacturer not confirmed (confidence={v.confidence:.2f}): {v.reason}"
    if not v.model_confirmed or v.model_match_type == "none":
        return (
            f"model not confirmed (match_type={v.model_match_type}, "
            f"confidence={v.confidence:.2f}): {v.reason}"
        )
    return f"confidence {v.confidence:.2f} below threshold: {v.reason}"
