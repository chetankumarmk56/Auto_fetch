"""Link discovery for landing-page following (Fix 1) and provenance (Fix 3).

Pure helpers, no network: given HTML text or PDF bytes, pull out the PDF links
they point to and rank the ones that look like an owner's manual first.
"""

from __future__ import annotations

import io
import re
from urllib.parse import urljoin

from pypdf import PdfReader

from autofetch.config import MANUAL_LINK_HINTS

# href="...pdf" / href='...pdf?query'
_HREF_PDF_RE = re.compile(r"""href\s*=\s*["']([^"']+?\.pdf(?:\?[^"']*)?)["']""", re.IGNORECASE)
# Any absolute PDF URL sitting in the markup (incl. embedded JSON/state blobs).
# Requires a host, then a "/path", then ".pdf" — so bare "www.pdf"-style false
# hits (no path segment) are ignored.
_ABS_PDF_RE = re.compile(
    r"""https?://[^\s"'<>()/]+\.[^\s"'<>()/]+/[^\s"'<>()]+?\.pdf(?:\?[^\s"'<>()]*)?""",
    re.IGNORECASE,
)
# Any absolute-ish URL (incl. protocol-relative //host/…) sitting in the markup,
# so we can also catch non-".pdf" document/media-delivery endpoints embedded as
# inline JSON in JS-rendered pages.
_URLISH_RE = re.compile(r"""(?:https?:)?//[^\s"'<>()\\]+""", re.IGNORECASE)
# Path fragments that mark a document / media-delivery endpoint (not a .pdf).
_DOC_ENDPOINT_HINTS = (
    "getmediatype", "downloadfile", "downloadcenter", "/document", "/documents/",
    "/literature", "/manuals", "/manual", "useandcare", "use-and-care",
    "owners-manual", "ownersmanual", "owner-manual", "/media/download",
)
# Asset extensions to ignore when scanning embedded URLs.
_ASSET_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|svg|webp|css|js|mjs|woff2?|ttf|ico|mp4|webm|json)(?:$|[?#])",
    re.IGNORECASE,
)

_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    return _ALNUM_RE.sub("", text.lower())


def discover_pdf_links(html: str, base_url: str) -> list[str]:
    """Return de-duplicated, absolute PDF URLs referenced by an HTML page."""
    seen: set[str] = set()
    out: list[str] = []
    for match in _HREF_PDF_RE.finditer(html):
        absolute = urljoin(base_url, match.group(1))
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    for match in _ABS_PDF_RE.finditer(html):
        url = match.group(0)
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def discover_document_urls(html: str, base_url: str) -> list[str]:
    """Direct PDF links PLUS embedded document/media-endpoint URLs.

    Many JS-rendered pages don't put the manual in an <a href>; they embed the
    document list as inline JSON, often as a media-delivery endpoint (e.g.
    `getMediaType.do?…` or `downloadfile?…`) rather than a `.pdf` URL. We scan the
    raw source for both, so validation can attempt them.
    """
    out = discover_pdf_links(html, base_url)  # direct .pdf links first
    seen = set(out)
    for match in _URLISH_RE.finditer(html):
        raw = match.group(0)
        low = raw.lower()
        if ".pdf" in low:  # already handled by the PDF scan
            continue
        if not any(hint in low for hint in _DOC_ENDPOINT_HINTS):
            continue
        if _ASSET_EXT_RE.search(low):
            continue
        absolute = urljoin(base_url, raw)  # resolves protocol-relative //host/…
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    return out


def looks_like_manual_or_doc(link: str, model: str = "") -> bool:
    """True if a link looks like a manual / document (not a catalog, image, etc.)."""
    low = link.lower()
    if any(hint in low for hint in MANUAL_LINK_HINTS):
        return True
    if any(hint in low for hint in _DOC_ENDPOINT_HINTS):
        return True
    return bool(model) and _norm(model) in _norm(link)


def extract_pdf_annotation_uris(pdf_bytes: bytes) -> list[str]:
    """Return URIs from a PDF's link annotations (e.g. a spec sheet's doc links)."""
    uris: list[str] = []
    seen: set[str] = set()
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except Exception:
        return []
    for page in reader.pages:
        try:
            annots = page.get("/Annots") or []
        except Exception:
            continue
        for annot in annots:
            try:
                obj = annot.get_object()
                action = obj.get("/A") or {}
                uri = action.get("/URI")
            except Exception:
                continue
            if uri:
                uri = str(uri)
                if uri not in seen:
                    seen.add(uri)
                    uris.append(uri)
    return uris


def rank_manual_links(links: list[str]) -> list[str]:
    """Order links so those that look like an owner's manual come first.

    Scores by how many manual hints (use & care / owner / manual / …) appear in
    the link. Ties keep original order (stable sort).
    """
    def score(link: str) -> int:
        low = link.lower()
        packed = _norm(link)
        return sum(1 for h in MANUAL_LINK_HINTS if h in low or _norm(h) in packed)

    return sorted(links, key=score, reverse=True)


def text_names_model(text: str, model: str) -> bool:
    """True if the exact model number appears in the text (normalised match)."""
    key = _norm(model)
    return bool(key) and key in _norm(text)
