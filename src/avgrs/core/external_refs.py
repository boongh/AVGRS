"""Domain-blind canonical ExternalRef normalization (arXiv, DOI, HTTP/HTTPS URLs)."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .errors import CoreError, CoreErrorCode

_ARXIV_ID = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z.-]*/[0-9]{7})(?:v[0-9]+)?")
_DOI_ID = re.compile(r"10\.[0-9]+(?:\.[0-9]+)*/\S+")


def _trim_doi(value: str) -> str:
    """Ignore trailing prose and slashes while retaining matched parentheses."""
    depth = end = 0
    for i, char in enumerate(value, start=1):
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                continue
            depth -= 1
        elif char in ".,;/":
            continue
        end = i
    return value[:end]


def _identifier(scheme: str, path: str) -> str | None:
    value = path.strip().lower()
    if scheme == "arxiv":
        value = value.rstrip("/").removesuffix(".pdf")
        if _ARXIV_ID.fullmatch(value):
            return f"arxiv:{value}"
    elif scheme == "doi":
        value = _trim_doi(value)
        if _DOI_ID.fullmatch(value):
            return f"doi:{value}"
    return None


def canonicalize_external_ref(raw: str) -> str:
    """Canonicalize an external paper/resource reference into a deterministic URI.

    Supported forms & canonical outputs:
    1. **arXiv** -> `arxiv:<id>` (lowercased, `.pdf` stripped, version suffix preserved
       when present, e.g. `1612.00796v2` or `hep-th/9901001v1`):
       - `arXiv:1612.00796`, `arxiv: 1612.00796v2`, `arxiv:hep-th/9901001v1`
       - `https://arxiv.org/abs/1612.00796v2`, `http://arxiv.org/pdf/1612.00796.pdf`,
         `https://arxiv.org/html/1612.00796v1`, `https://arxiv.org/e-print/1612.00796`,
         `https://ar5iv.labs.arxiv.org/html/1612.00796`
    2. **DOI** -> `doi:<registrant/suffix>` (lowercased, query/fragment and trailing
       slashes, sentence punctuation, and unmatched closing parentheses stripped):
       - `doi:10.1038/s41586-021-03819-2`, `DOI: 10.1038/S41586-021-03819-2`
       - `https://doi.org/10.1038/s41586-021-03819-2`,
         `http://dx.doi.org/10.1038/s41586-021-03819-2`
    3. **General HTTP/HTTPS URLs** -> normalized `http://...` or `https://...`:
       - Lowercase scheme and host; require non-empty host.
       - Strip default port (`:80` for `http`, `:443` for `https`).
       - Strip fragment (`#...`).
       - Strip `utm_*` tracking query parameters while preserving other query parameters
         in deterministic order.
       - Strip trailing `/` on non-root paths (keep root path without trailing slash,
         e.g., `https://example.com` and `https://example.com/paper`).
    4. **Rejected inputs** (raise `CoreError(INVALID_EXTERNAL_REF)`):
       - Empty / whitespace-only strings, non-URI bare words, unsupported/unsafe schemes
         (`javascript:`, `file:`, `data:`, `ftp:`, etc.), or URLs with missing host.

    Invariant:
    - Idempotent:
      `canonicalize_external_ref(canonicalize_external_ref(x))`
      equals `canonicalize_external_ref(x)`.
    """
    try:
        url = urlsplit(raw.strip())
        host, port = url.hostname, url.port
    except ValueError as exc:
        raise CoreError(CoreErrorCode.INVALID_EXTERNAL_REF, "Malformed URL") from exc

    if url.scheme in {"arxiv", "doi"} and not url.netloc:
        if ref := _identifier(url.scheme, url.path):
            return ref
        raise CoreError(CoreErrorCode.INVALID_EXTERNAL_REF, "Malformed identifier")

    if (
        url.scheme not in {"http", "https"}
        or not host
        or any(char.isspace() for char in url.netloc + url.path)
    ):
        raise CoreError(CoreErrorCode.INVALID_EXTERNAL_REF, "Invalid HTTP(S) URL")

    if port == (443 if url.scheme == "https" else 80):
        port = None
    path = url.path.rstrip("/")

    # Resolver sites also serve ordinary pages, so only rewrite matching IDs.
    if port is None and url.username is None:
        if host in {"arxiv.org", "ar5iv.labs.arxiv.org"}:
            route, _, paper = path.removeprefix("/").partition("/")
            if route in {"abs", "pdf", "html", "e-print"}:
                if ref := _identifier("arxiv", paper):
                    return ref
        elif host in {"doi.org", "dx.doi.org"}:
            if ref := _identifier("doi", path.removeprefix("/")):
                return ref

    # Preserve userinfo verbatim and retain brackets around IPv6 addresses.
    userinfo, separator, _ = url.netloc.rpartition("@")
    authority = userinfo + separator + (f"[{host}]" if ":" in host else host)
    if port is not None:
        authority += f":{port}"
    query = urlencode(
        sorted(
            (key, value)
            for key, value in parse_qsl(url.query, keep_blank_values=True)
            if not key.lower().startswith("utm_")
        )
    )
    return urlunsplit((url.scheme, authority, path, query, ""))
