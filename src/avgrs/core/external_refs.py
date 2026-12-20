"""Domain-blind canonical ExternalRef normalization (arXiv, DOI, HTTP/HTTPS URLs).

M1-I implementation target. Pure functions only.
"""

from __future__ import annotations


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
       sentence punctuation `. , ; )` stripped):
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
    raise NotImplementedError("M1-I: implement canonicalize_external_ref")
