"""Shared async HTTP helpers built on httpx.

Centralises timeouts, redirect policy, a browser-ish User-Agent, and the
size-capped PDF download so no strategy has to reinvent them.
"""

from __future__ import annotations

import httpx

from autofetch.config import (
    DOWNLOAD_TIMEOUT_SECONDS,
    HTTP_TIMEOUT_SECONDS,
    MAX_PDF_BYTES,
    VALIDATION_PREFIX_BYTES,
)

# A realistic browser header set. Many manufacturer sites (e.g. Whirlpool /
# KitchenAid behind Akamai) block a bare/"bot" User-Agent — a plain bot UA hangs
# (ReadTimeout) and even a browser UA alone gets a 403 block page. The full set
# below (UA + Accept + Accept-Language + Accept-Encoding + Sec-Fetch-* +
# Upgrade-Insecure-Requests) reliably fetches those PDFs. `br` requires the
# `brotli` package (in requirements) so httpx can decode brotli responses.
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}


class DownloadError(Exception):
    """Raised for any recoverable problem while downloading a candidate PDF."""


class NotPdfError(DownloadError):
    """The response wasn't a PDF (e.g. an HTML landing page).

    Distinct from DownloadError so callers can treat such a URL as a stepping
    stone — fetch the HTML and follow its links to the real manual PDF — rather
    than discarding the candidate outright.
    """


def make_client() -> httpx.AsyncClient:
    """Create a configured AsyncClient. Caller owns the lifecycle (use `async with`)."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(HTTP_TIMEOUT_SECONDS),
        follow_redirects=True,
        headers=dict(_DEFAULT_HEADERS),
    )


async def fetch_text(client: httpx.AsyncClient, url: str) -> str:
    """GET a page and return its body text. Raises httpx errors on failure."""
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.text


async def download_pdf(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int = MAX_PDF_BYTES,
    timeout: float = DOWNLOAD_TIMEOUT_SECONDS,
) -> bytes:
    """Stream-download a PDF with a hard size cap and a PDF-signature check.

    Streaming lets us abort as soon as the byte budget is exceeded rather than
    buffering an unbounded response. Raises DownloadError on any problem.
    """
    try:
        async with client.stream("GET", url, timeout=timeout) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise DownloadError(
                        f"exceeds size cap of {max_bytes} bytes"
                    )
                chunks.append(chunk)
    except DownloadError:
        raise
    except httpx.HTTPError as exc:
        # Some httpx errors (e.g. ReadTimeout) stringify to '' — include the type
        # so the failure reason is never blank in the attempts log.
        detail = str(exc).strip() or type(exc).__name__
        raise DownloadError(f"http error: {detail}") from exc

    data = b"".join(chunks)
    if not data:
        raise DownloadError("empty response body")
    # A genuine PDF starts with the "%PDF" magic bytes. This cheaply rejects
    # HTML error pages that were served with a 200 status.
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise NotPdfError("response is not a PDF (missing %PDF header)")
    return data


async def download_pdf_prefix(
    client: httpx.AsyncClient,
    url: str,
    *,
    prefix_bytes: int = VALIDATION_PREFIX_BYTES,
    timeout: float = DOWNLOAD_TIMEOUT_SECONDS,
) -> bytes:
    """Fetch only the first `prefix_bytes` of a PDF, for the validation pass.

    Sends an HTTP Range request (well-behaved servers reply 206 with just the
    prefix) and also stops reading after `prefix_bytes`, so we never pull the
    whole file even when the server ignores Range. Returns the (possibly
    truncated) prefix; size is NOT a rejection reason here. Raises DownloadError
    only for a transport error, an empty body, or a non-PDF response.
    """
    headers = {"Range": f"bytes=0-{prefix_bytes - 1}"}
    try:
        async with client.stream("GET", url, headers=headers, timeout=timeout) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                chunks.append(chunk)
                total += len(chunk)
                if total >= prefix_bytes:
                    break
    except httpx.HTTPError as exc:
        # Some httpx errors (e.g. ReadTimeout) stringify to '' — include the type
        # so the failure reason is never blank in the attempts log.
        detail = str(exc).strip() or type(exc).__name__
        raise DownloadError(f"http error: {detail}") from exc

    data = b"".join(chunks)[:prefix_bytes]
    if not data:
        raise DownloadError("empty response body")
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise NotPdfError("response is not a PDF (missing %PDF header)")
    return data
