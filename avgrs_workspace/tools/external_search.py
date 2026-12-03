"""Search free external scholarly literature APIs and normalize HTML-friendly URLs."""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

DEFAULT_SOURCES: tuple[str, ...] = (
    "arxiv",
    "techrxiv",
    "semantic_scholar",
    "openalex",
    "europe_pmc",
)
ALL_SOURCES: tuple[str, ...] = (
    "arxiv",
    "techrxiv",
    "semantic_scholar",
    "openalex",
    "europe_pmc",
    "crossref",
)

USER_AGENT = "AVGRS-ExternalSearch/1.0 (mailto:avgrs@local.dev)"
DEFAULT_LIMIT = 5
MIN_LIMIT = 1
MAX_LIMIT = 20
DEFAULT_TIMEOUT = 15.0
MAX_RESPONSE_BYTES = 10 * 1024 * 1024

Fetcher = Callable[[str, dict[str, str], float], bytes]

_BLOCK_TAG_RE = re.compile(
    r"</?(?:[a-zA-Z0-9_-]+:)?(?:p|sec|title|list|list-item|br|hr|div|abstract|"
    r"blockquote|li|tr|td|th|h[1-6])(?:\s+[^<>]*)?\s*/?>",
    flags=re.IGNORECASE,
)
_INLINE_TAG_RE = re.compile(
    r"</?[a-zA-Z][a-zA-Z0-9:_-]*(?:\s+[^<>]*)?\s*/?>",
)
_ARXIV_URL_RE = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)?arxiv\.org/(?:abs|pdf|html|e-print)/([^?#\s]+)",
    flags=re.IGNORECASE,
)
_ARXIV_DOI_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/)?10\.48550/arxiv\.([^?#\s]+)$",
    flags=re.IGNORECASE,
)
_ARXIV_BARE_RE = re.compile(
    r"^(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z-]+)?/\d{7})(?:v\d+)?$",
    flags=re.IGNORECASE,
)
_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)",
    flags=re.IGNORECASE,
)
_YEAR_RE = re.compile(r"(?<!\d)((?:1[89]|2[01])\d{2})(?!\d)")


def _clean_whitespace(text: Any) -> str | None:
    if text is None:
        return None
    cleaned = re.sub(r"\s+", " ", str(text)).strip()
    return cleaned or None


def _strip_jats_or_xml(text: Any) -> str | None:
    if text is None:
        return None
    raw = str(text)
    if not raw.strip():
        return None
    without_blocks = _BLOCK_TAG_RE.sub(" ", raw)
    without_tags = _INLINE_TAG_RE.sub("", without_blocks)
    return _clean_whitespace(html.unescape(without_tags))


def _clean_http_url(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return text


def _is_pdf_url(url: str | None) -> bool:
    if not url:
        return False
    parts = urllib.parse.urlsplit(url.strip())
    path_lower = parts.path.lower()
    host_lower = (parts.hostname or "").lower()
    if path_lower.endswith(".pdf"):
        return True
    if (host_lower == "arxiv.org" or host_lower.endswith(".arxiv.org")) and path_lower.startswith("/pdf/"):
        return True
    if "/doi/pdf/" in path_lower or "/doi/epdf/" in path_lower or "/content/pdf/" in path_lower:
        return True
    return False


def _extract_arxiv_id(raw: Any, *, allow_bare: bool = True) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    match = _ARXIV_URL_RE.match(text)
    if match:
        candidate = match.group(1).strip().rstrip("/")
    elif match_doi := _ARXIV_DOI_RE.match(text):
        candidate = match_doi.group(1).strip().rstrip("/")
    elif text.lower().startswith("arxiv:"):
        candidate = text[6:].strip().rstrip("/")
    elif allow_bare and _ARXIV_BARE_RE.match(text):
        candidate = text
    else:
        return None

    if candidate.lower().endswith(".pdf"):
        candidate = candidate[:-4]
    return candidate or None


def _normalize_doi(raw: Any) -> str | None:
    if raw is None:
        return None
    text = _DOI_PREFIX_RE.sub("", str(raw).strip()).strip()
    if not text or not text.startswith("10."):
        return None
    return text


def _normalize_pmcid(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.lower().startswith(("http://", "https://")):
        match = re.search(r"/articles/([^/?#]+)", text, flags=re.IGNORECASE)
        if not match:
            return None
        text = match.group(1).strip()
    if text.upper().startswith("PMC"):
        suffix = text[3:].strip()
        return f"PMC{suffix}" if suffix else None
    return f"PMC{text}"


def _parse_year(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if 1000 <= raw <= 2100 else None
    match = _YEAR_RE.search(str(raw))
    if not match:
        return None
    year = int(match.group(1))
    return year if 1000 <= year <= 2100 else None


def _parse_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    return None


def _dedup_arxiv_id(arxiv_id: str) -> str:
    return re.sub(r"v\d+$", "", arxiv_id.strip().lower())


def _dedup_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def _html_url_rank(url: str | None) -> int:
    if not url or _is_pdf_url(url):
        return 0
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    path = urllib.parse.urlsplit(url).path.lower()
    if (host == "arxiv.org" or host.endswith(".arxiv.org")) and path.startswith("/html/"):
        return 4
    if host == "pmc.ncbi.nlm.nih.gov" and path.startswith("/articles/pmc"):
        return 4
    if host.endswith("europepmc.org") or host.endswith("techrxiv.org"):
        return 3
    if host in ("doi.org", "dx.doi.org", "www.semanticscholar.org", "semanticscholar.org", "openalex.org"):
        return 1
    return 2


def _build_record(
    *,
    source: str,
    title: str,
    authors: list[str] | None = None,
    year: int | None = None,
    abstract: str | None = None,
    url: str | None = None,
    html_url: str | None = None,
    pdf_url: str | None = None,
    likely_html: bool | None = None,
    arxiv_id: str | None = None,
    doi: str | None = None,
    pmcid: str | None = None,
    citation_count: int | None = None,
) -> dict[str, Any]:
    clean_html = html_url if (html_url and not _is_pdf_url(html_url)) else None
    resolved_likely = bool(clean_html) if likely_html is None else bool(likely_html and clean_html)
    return {
        "title": title,
        "authors": list(authors or []),
        "year": year,
        "abstract": abstract,
        "url": url,
        "html_url": clean_html,
        "pdf_url": pdf_url,
        "likely_html": resolved_likely,
        "arxiv_id": arxiv_id,
        "doi": doi,
        "pmcid": pmcid,
        "citation_count": citation_count,
        "source": source,
        "sources": [source],
    }


def _default_fetch(url: str, headers: dict[str, str], timeout: float) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"Refusing non-HTTPS URL: {url}")
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except OSError:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Request failed: {exc.reason}") from exc
    if len(data) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"Response exceeded {MAX_RESPONSE_BYTES} byte limit")
    return data


def _fetch_bytes(
    url: str,
    headers: dict[str, str],
    timeout: float,
    fetcher: Fetcher | None,
) -> bytes:
    active = fetcher if fetcher is not None else _default_fetch
    raw = active(url, headers, timeout)
    if isinstance(raw, str):
        return raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError(f"Fetcher must return bytes, got {type(raw).__name__}")
    return bytes(raw)


def _fetch_json(
    url: str,
    headers: dict[str, str],
    timeout: float,
    fetcher: Fetcher | None,
) -> dict[str, Any]:
    raw = _fetch_bytes(url, headers, timeout, fetcher)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object response")
    return data


def _search_arxiv(
    query: str,
    limit: int,
    timeout: float,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    q = urllib.parse.quote_plus(query)
    url = f"https://export.arxiv.org/api/query?search_query=all:{q}&start=0&max_results={limit}"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.8",
    }
    raw = _fetch_bytes(url, headers, timeout, fetcher)
    root = ET.fromstring(raw.decode("utf-8"))

    results: list[dict[str, Any]] = []
    for elem in root:
        if elem.tag.rsplit("}", 1)[-1] != "entry":
            continue

        entry_id_text: str | None = None
        title_text: str | None = None
        summary_text: str | None = None
        published_text: str | None = None
        updated_text: str | None = None
        doi_text: str | None = None
        authors: list[str] = []
        link_hrefs: list[str] = []

        for child in elem:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "id":
                entry_id_text = child.text
            elif tag == "title":
                title_text = child.text
            elif tag == "summary":
                summary_text = child.text
            elif tag == "published":
                published_text = child.text
            elif tag == "updated":
                updated_text = child.text
            elif tag == "doi":
                doi_text = child.text
            elif tag == "author":
                for author_child in child:
                    if author_child.tag.rsplit("}", 1)[-1] == "name":
                        author_name = _clean_whitespace(author_child.text)
                        if author_name:
                            authors.append(author_name)
            elif tag == "link":
                href = _clean_http_url(child.attrib.get("href"))
                if href:
                    link_hrefs.append(href)

        if entry_id_text and "/api/errors" in entry_id_text:
            err_msg = _clean_whitespace(summary_text or title_text) or "Unknown arXiv API error"
            raise RuntimeError(f"arXiv API error: {err_msg}")

        title = _clean_whitespace(title_text)
        if not title:
            continue

        arxiv_id = _extract_arxiv_id(entry_id_text)
        if not arxiv_id:
            for href in link_hrefs:
                arxiv_id = _extract_arxiv_id(href, allow_bare=False)
                if arxiv_id:
                    break

        abs_url = f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else _clean_http_url(entry_id_text)
        html_url = f"https://arxiv.org/html/{arxiv_id}" if arxiv_id else None
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else None

        results.append(
            _build_record(
                source="arxiv",
                title=title,
                authors=authors,
                year=_parse_year(published_text or updated_text),
                abstract=_clean_whitespace(summary_text),
                url=abs_url,
                html_url=html_url,
                pdf_url=pdf_url,
                likely_html=True if html_url else False,
                arxiv_id=arxiv_id,
                doi=_normalize_doi(doi_text),
            )
        )
        if len(results) >= limit:
            break
    return results


def _parse_crossref_date_year(item: dict[str, Any]) -> int | None:
    for key in ("published-print", "published-online", "published", "issued", "created", "deposited"):
        block = item.get(key)
        if not isinstance(block, dict):
            continue
        date_parts = block.get("date-parts")
        if isinstance(date_parts, list) and date_parts and isinstance(date_parts[0], list) and date_parts[0]:
            year = _parse_year(date_parts[0][0])
            if year is not None:
                return year
    return _parse_year(item.get("year"))


def _parse_crossref_authors(raw_authors: Any) -> list[str]:
    if not isinstance(raw_authors, list):
        return []
    authors: list[str] = []
    for entry in raw_authors:
        if isinstance(entry, str):
            cleaned = _clean_whitespace(entry)
            if cleaned:
                authors.append(cleaned)
            continue
        if not isinstance(entry, dict):
            continue
        given = _clean_whitespace(entry.get("given")) or ""
        family = _clean_whitespace(entry.get("family")) or ""
        full = _clean_whitespace(f"{given} {family}") or _clean_whitespace(entry.get("name"))
        if full:
            authors.append(full)
    return authors


def _parse_crossref_items(
    payload: dict[str, Any],
    *,
    source: str,
    limit: int,
) -> list[dict[str, Any]]:
    if payload.get("status") == "failed":
        raise RuntimeError(f"Crossref API error: {payload.get('message')}")
    message = payload.get("message")
    if not isinstance(message, dict):
        raise ValueError("Invalid Crossref response: missing message object")
    items = message.get("items")
    if not isinstance(items, list):
        raise ValueError("Invalid Crossref response: missing message.items list")

    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_title = item.get("title")
        if isinstance(raw_title, list):
            title_candidate = next((t for t in raw_title if isinstance(t, str) and t.strip()), None)
        else:
            title_candidate = raw_title
        title = _strip_jats_or_xml(title_candidate)
        if not title:
            continue

        doi = _normalize_doi(item.get("DOI") or item.get("doi"))
        resource = item.get("resource") if isinstance(item.get("resource"), dict) else {}
        primary = resource.get("primary") if isinstance(resource.get("primary"), dict) else {}
        primary_url = _clean_http_url(primary.get("URL") or primary.get("url"))
        item_url = _clean_http_url(item.get("URL") or item.get("url"))
        canonical_url = item_url or primary_url or (f"https://doi.org/{doi}" if doi else None)

        links = item.get("link") if isinstance(item.get("link"), list) else []
        pdf_url: str | None = None
        explicit_html_url: str | None = None
        link_urls: list[str] = []

        for lnk in links:
            if not isinstance(lnk, dict):
                continue
            lnk_url = _clean_http_url(lnk.get("URL") or lnk.get("url"))
            if not lnk_url:
                continue
            link_urls.append(lnk_url)
            ctype = str(lnk.get("content-type", "")).strip().lower()
            if _is_pdf_url(lnk_url) or ctype == "application/pdf":
                if pdf_url is None or (
                    not urllib.parse.urlsplit(pdf_url).path.lower().endswith(".pdf")
                    and urllib.parse.urlsplit(lnk_url).path.lower().endswith(".pdf")
                ):
                    pdf_url = lnk_url
            elif ctype in ("text/html", "application/xhtml+xml", "text/xml", "application/xml") and explicit_html_url is None:
                explicit_html_url = lnk_url

        arxiv_id = _extract_arxiv_id(doi, allow_bare=False)
        if not arxiv_id:
            for candidate_url in (primary_url, item_url, *link_urls):
                arxiv_id = _extract_arxiv_id(candidate_url, allow_bare=False)
                if arxiv_id:
                    break

        html_url: str | None = None
        if arxiv_id:
            html_url = f"https://arxiv.org/html/{arxiv_id}"
        elif explicit_html_url and not _is_pdf_url(explicit_html_url):
            html_url = explicit_html_url
        elif primary_url and not _is_pdf_url(primary_url):
            html_url = primary_url
        elif canonical_url and not _is_pdf_url(canonical_url):
            html_url = canonical_url

        results.append(
            _build_record(
                source=source,
                title=title,
                authors=_parse_crossref_authors(item.get("author")),
                year=_parse_crossref_date_year(item),
                abstract=_strip_jats_or_xml(item.get("abstract")),
                url=canonical_url,
                html_url=html_url,
                pdf_url=pdf_url,
                likely_html=bool(html_url),
                arxiv_id=arxiv_id,
                doi=doi,
                citation_count=_parse_int(item.get("is-referenced-by-count")),
            )
        )
        if len(results) >= limit:
            break
    return results


def _search_techrxiv(
    query: str,
    limit: int,
    timeout: float,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    q = urllib.parse.quote_plus(query)
    url = f"https://api.crossref.org/works?filter=prefix:10.36227&query={q}&rows={limit}"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    payload = _fetch_json(url, headers, timeout, fetcher)
    return _parse_crossref_items(payload, source="techrxiv", limit=limit)


def _search_crossref(
    query: str,
    limit: int,
    timeout: float,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    q = urllib.parse.quote_plus(query)
    url = f"https://api.crossref.org/works?query={q}&rows={limit}"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    payload = _fetch_json(url, headers, timeout, fetcher)
    return _parse_crossref_items(payload, source="crossref", limit=limit)


def _search_semantic_scholar(
    query: str,
    limit: int,
    timeout: float,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    q = urllib.parse.quote_plus(query)
    url = (
        f"https://api.semanticscholar.org/graph/v1/paper/search"
        f"?query={q}&limit={limit}"
        f"&fields=paperId,title,abstract,year,authors,url,openAccessPdf,externalIds,citationCount"
    )
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    api_key = os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
    if api_key:
        headers["x-api-key"] = api_key

    payload = _fetch_json(url, headers, timeout, fetcher)
    if "data" not in payload:
        err_msg = payload.get("error") or payload.get("message") or "missing data field"
        raise RuntimeError(f"Semantic Scholar API error: {err_msg}")
    items = payload.get("data")
    if not isinstance(items, list):
        raise ValueError("Invalid Semantic Scholar response: data is not a list")

    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = _clean_whitespace(item.get("title"))
        if not title:
            continue

        authors: list[str] = []
        for author in item.get("authors") or []:
            if isinstance(author, dict):
                name = _clean_whitespace(author.get("name"))
            else:
                name = _clean_whitespace(author)
            if name:
                authors.append(name)

        ext_ids = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
        arxiv_id = _extract_arxiv_id(ext_ids.get("ArXiv"))
        doi = _normalize_doi(ext_ids.get("DOI"))
        pmcid = _normalize_pmcid(ext_ids.get("PubMedCentral"))

        s2_url = _clean_http_url(item.get("url"))
        oa_pdf = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
        pdf_url = _clean_http_url(oa_pdf.get("url"))

        html_url: str | None = None
        if arxiv_id:
            html_url = f"https://arxiv.org/html/{arxiv_id}"
        elif pmcid:
            html_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        elif s2_url and not _is_pdf_url(s2_url):
            html_url = s2_url

        canonical_url = (
            s2_url
            or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else None)
            or (f"https://doi.org/{doi}" if doi else None)
        )

        results.append(
            _build_record(
                source="semantic_scholar",
                title=title,
                authors=authors,
                year=_parse_year(item.get("year")),
                abstract=_clean_whitespace(item.get("abstract")),
                url=canonical_url,
                html_url=html_url,
                pdf_url=pdf_url,
                likely_html=bool(html_url),
                arxiv_id=arxiv_id,
                doi=doi,
                pmcid=pmcid,
                citation_count=_parse_int(item.get("citationCount")),
            )
        )
        if len(results) >= limit:
            break
    return results


def _reconstruct_openalex_abstract(inv_index: Any) -> str | None:
    if not isinstance(inv_index, dict) or not inv_index:
        return None
    tokens: list[tuple[int, str]] = []
    for word, positions in inv_index.items():
        if not isinstance(word, str) or not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and not isinstance(pos, bool):
                tokens.append((pos, word))
    if not tokens:
        return None
    tokens.sort(key=lambda pair: pair[0])
    return _clean_whitespace(" ".join(word for _, word in tokens))


def _search_openalex(
    query: str,
    limit: int,
    timeout: float,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    q = urllib.parse.quote_plus(query)
    url = f"https://api.openalex.org/works?search={q}&per-page={limit}"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    payload = _fetch_json(url, headers, timeout, fetcher)
    if "results" not in payload:
        err_msg = payload.get("error") or payload.get("message") or "missing results field"
        raise RuntimeError(f"OpenAlex API error: {err_msg}")
    items = payload.get("results")
    if not isinstance(items, list):
        raise ValueError("Invalid OpenAlex response: results is not a list")

    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = _clean_whitespace(item.get("display_name") or item.get("title"))
        if not title:
            continue

        authors: list[str] = []
        for authorship in item.get("authorships") or []:
            if not isinstance(authorship, dict):
                continue
            author_obj = authorship.get("author") if isinstance(authorship.get("author"), dict) else {}
            name = _clean_whitespace(
                author_obj.get("display_name") or authorship.get("raw_author_name")
            )
            if name:
                authors.append(name)

        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        doi = _normalize_doi(item.get("doi") or ids.get("doi"))
        pmcid = _normalize_pmcid(ids.get("pmcid"))

        primary_loc = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
        best_oa_loc = item.get("best_oa_location") if isinstance(item.get("best_oa_location"), dict) else {}
        oa_info = item.get("open_access") if isinstance(item.get("open_access"), dict) else {}
        locations = item.get("locations") if isinstance(item.get("locations"), list) else []

        arxiv_id = _extract_arxiv_id(ids.get("arxiv"), allow_bare=True)
        if not arxiv_id:
            arxiv_id = _extract_arxiv_id(doi, allow_bare=False)
        if not arxiv_id:
            candidate_urls: list[Any] = [
                primary_loc.get("landing_page_url"),
                primary_loc.get("pdf_url"),
                best_oa_loc.get("landing_page_url"),
                best_oa_loc.get("pdf_url"),
                oa_info.get("oa_url"),
            ]
            for loc in locations:
                if isinstance(loc, dict):
                    candidate_urls.extend(
                        (loc.get("landing_page_url"), loc.get("pdf_url"), loc.get("id"))
                    )
            for cand in candidate_urls:
                arxiv_id = _extract_arxiv_id(cand, allow_bare=False)
                if arxiv_id:
                    break

        landing_url = _clean_http_url(primary_loc.get("landing_page_url"))
        oa_landing_url = _clean_http_url(best_oa_loc.get("landing_page_url"))

        pdf_candidates: list[str | None] = [
            _clean_http_url(primary_loc.get("pdf_url")),
            _clean_http_url(best_oa_loc.get("pdf_url")),
        ]
        oa_url = _clean_http_url(oa_info.get("oa_url"))
        if oa_url and _is_pdf_url(oa_url):
            pdf_candidates.append(oa_url)
        for loc in locations:
            if isinstance(loc, dict):
                pdf_candidates.append(_clean_http_url(loc.get("pdf_url")))
        if arxiv_id:
            pdf_candidates.append(f"https://arxiv.org/pdf/{arxiv_id}.pdf")
        pdf_url = next((cand for cand in pdf_candidates if cand), None)

        html_url: str | None = None
        if arxiv_id:
            html_url = f"https://arxiv.org/html/{arxiv_id}"
        elif landing_url and not _is_pdf_url(landing_url):
            html_url = landing_url
        elif pmcid:
            html_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        elif oa_landing_url and not _is_pdf_url(oa_landing_url):
            html_url = oa_landing_url

        canonical_url = (
            landing_url
            or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else None)
            or (f"https://doi.org/{doi}" if doi else None)
            or _clean_http_url(item.get("id"))
        )

        results.append(
            _build_record(
                source="openalex",
                title=title,
                authors=authors,
                year=_parse_year(item.get("publication_year") or item.get("publication_date")),
                abstract=_reconstruct_openalex_abstract(item.get("abstract_inverted_index")),
                url=canonical_url,
                html_url=html_url,
                pdf_url=pdf_url,
                likely_html=bool(html_url),
                arxiv_id=arxiv_id,
                doi=doi,
                pmcid=pmcid,
                citation_count=_parse_int(item.get("cited_by_count")),
            )
        )
        if len(results) >= limit:
            break
    return results


def _parse_europe_pmc_authors(item: dict[str, Any]) -> list[str]:
    authors: list[str] = []
    author_list = item.get("authorList")
    if isinstance(author_list, dict):
        raw_authors = author_list.get("author")
        if isinstance(raw_authors, list):
            for entry in raw_authors:
                if not isinstance(entry, dict):
                    continue
                name = _clean_whitespace(entry.get("fullName"))
                if not name:
                    first = _clean_whitespace(entry.get("firstName")) or ""
                    last = _clean_whitespace(entry.get("lastName")) or ""
                    name = _clean_whitespace(f"{first} {last}")
                if not name:
                    name = _clean_whitespace(entry.get("collectiveName"))
                if name:
                    authors.append(name)
    if authors:
        return authors

    author_str = _clean_whitespace(item.get("authorString"))
    if not author_str:
        return []
    cleaned_str = author_str.rstrip(".")
    return [part.strip() for part in cleaned_str.split(",") if part.strip()]


def _search_europe_pmc(
    query: str,
    limit: int,
    timeout: float,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    q = urllib.parse.quote_plus(query)
    url = (
        f"https://www.ebi.ac.uk/europepmc/webservices/rest/search"
        f"?query={q}&format=json&resultType=core&pageSize={limit}"
    )
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    payload = _fetch_json(url, headers, timeout, fetcher)
    result_list = payload.get("resultList")
    if not isinstance(result_list, dict):
        raise ValueError("Invalid Europe PMC response: missing resultList object")
    items = result_list.get("result")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("Invalid Europe PMC response: resultList.result is not a list")

    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = _strip_jats_or_xml(item.get("title"))
        if not title:
            continue

        pmcid = _normalize_pmcid(item.get("pmcid"))
        doi = _normalize_doi(item.get("doi"))
        arxiv_id = _extract_arxiv_id(doi, allow_bare=False)

        epmc_source = _clean_whitespace(item.get("source"))
        epmc_id = _clean_whitespace(item.get("id"))
        pmid = _clean_whitespace(item.get("pmid"))
        epmc_landing: str | None = None
        if epmc_source and epmc_id:
            epmc_landing = (
                f"https://europepmc.org/article/"
                f"{urllib.parse.quote(epmc_source, safe='')}/"
                f"{urllib.parse.quote(epmc_id, safe='')}"
            )
        elif pmid:
            epmc_landing = f"https://europepmc.org/article/MED/{urllib.parse.quote(pmid, safe='')}"

        pdf_url: str | None = None
        fallback_html: str | None = None
        ft_list = item.get("fullTextUrlList") if isinstance(item.get("fullTextUrlList"), dict) else {}
        ft_urls = ft_list.get("fullTextUrl") if isinstance(ft_list.get("fullTextUrl"), list) else []
        for entry in ft_urls:
            if not isinstance(entry, dict):
                continue
            entry_url = _clean_http_url(entry.get("url"))
            if not entry_url:
                continue
            style = str(entry.get("documentStyle", "")).strip().lower()
            if style == "pdf" or _is_pdf_url(entry_url):
                if pdf_url is None:
                    pdf_url = entry_url
            elif style in ("html", "xml") and fallback_html is None:
                fallback_html = entry_url

        if pmcid:
            html_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        elif epmc_landing:
            html_url = epmc_landing
        elif fallback_html:
            html_url = fallback_html
        else:
            html_url = f"https://doi.org/{doi}" if doi else None

        canonical_url = (
            epmc_landing
            or html_url
            or (f"https://doi.org/{doi}" if doi else None)
        )

        results.append(
            _build_record(
                source="europe_pmc",
                title=title,
                authors=_parse_europe_pmc_authors(item),
                year=_parse_year(item.get("pubYear") or item.get("firstPublicationDate")),
                abstract=_strip_jats_or_xml(item.get("abstractText")),
                url=canonical_url,
                html_url=html_url,
                pdf_url=pdf_url,
                likely_html=bool(html_url),
                arxiv_id=arxiv_id,
                doi=doi,
                pmcid=pmcid,
                citation_count=_parse_int(item.get("citedByCount")),
            )
        )
        if len(results) >= limit:
            break
    return results


SOURCE_ADAPTERS: dict[str, Callable[[str, int, float, Fetcher | None], list[dict[str, Any]]]] = {
    "arxiv": _search_arxiv,
    "techrxiv": _search_techrxiv,
    "semantic_scholar": _search_semantic_scholar,
    "openalex": _search_openalex,
    "europe_pmc": _search_europe_pmc,
    "crossref": _search_crossref,
}


def _record_keys(record: dict[str, Any]) -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = []
    if record.get("arxiv_id"):
        keys.append(("arxiv", _dedup_arxiv_id(str(record["arxiv_id"]))))
    if record.get("doi"):
        keys.append(("doi", str(record["doi"]).strip().lower()))
    if record.get("title"):
        norm_title = _dedup_title(str(record["title"]))
        if norm_title:
            keys.append(("title", norm_title))
    return keys


def _has_identifier_conflict(existing: dict[str, Any], incoming: dict[str, Any]) -> bool:
    ex_arxiv = existing.get("arxiv_id")
    in_arxiv = incoming.get("arxiv_id")
    if ex_arxiv and in_arxiv and _dedup_arxiv_id(ex_arxiv) != _dedup_arxiv_id(in_arxiv):
        return True

    ex_doi = existing.get("doi")
    in_doi = incoming.get("doi")
    if ex_doi and in_doi:
        d1 = ex_doi.strip().lower()
        d2 = in_doi.strip().lower()
        if d1 != d2 and not (d1.startswith("10.48550/arxiv.") or d2.startswith("10.48550/arxiv.")):
            # Different non-arXiv DOIs should only merge if they explicitly share an arXiv ID.
            if not (ex_arxiv and in_arxiv and _dedup_arxiv_id(ex_arxiv) == _dedup_arxiv_id(in_arxiv)):
                return True
    return False


def _merge_records(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    for src in incoming.get("sources") or ():
        if src not in existing["sources"]:
            existing["sources"].append(src)
    if existing["sources"]:
        existing["source"] = existing["sources"][0]

    in_title = incoming.get("title")
    if in_title and (
        not existing.get("title")
        or (existing["title"].endswith("...") and not in_title.endswith("..."))
        or len(in_title) > len(existing["title"])
    ):
        existing["title"] = in_title

    if len(incoming.get("authors") or ()) > len(existing.get("authors") or ()):
        existing["authors"] = list(incoming["authors"])

    if existing.get("year") is None and incoming.get("year") is not None:
        existing["year"] = incoming["year"]

    in_abs = incoming.get("abstract")
    ex_abs = existing.get("abstract")
    if in_abs and (not ex_abs or len(in_abs) > len(ex_abs)):
        existing["abstract"] = in_abs

    in_arxiv = incoming.get("arxiv_id")
    ex_arxiv = existing.get("arxiv_id")
    if in_arxiv and (not ex_arxiv or ("v" in in_arxiv and "v" not in ex_arxiv)):
        existing["arxiv_id"] = in_arxiv

    if not existing.get("doi") and incoming.get("doi"):
        existing["doi"] = incoming["doi"]

    if not existing.get("pmcid") and incoming.get("pmcid"):
        existing["pmcid"] = incoming["pmcid"]

    if _html_url_rank(incoming.get("html_url")) > _html_url_rank(existing.get("html_url")):
        existing["html_url"] = incoming["html_url"]

    existing["likely_html"] = bool(
        existing.get("likely_html") or incoming.get("likely_html") or existing.get("html_url")
    )

    in_pdf = incoming.get("pdf_url")
    ex_pdf = existing.get("pdf_url")
    if in_pdf and (
        not ex_pdf
        or ("arxiv.org/pdf/" in in_pdf.lower() and "arxiv.org/pdf/" not in ex_pdf.lower())
    ):
        existing["pdf_url"] = in_pdf

    if not existing.get("url") and incoming.get("url"):
        existing["url"] = incoming["url"]

    in_cc = incoming.get("citation_count")
    ex_cc = existing.get("citation_count")
    if in_cc is not None and (ex_cc is None or in_cc > ex_cc):
        existing["citation_count"] = in_cc


def _deduplicate_records(
    per_source_results: dict[str, list[dict[str, Any]]],
    sources_order: list[str],
) -> list[dict[str, Any]]:
    ordered_incoming: list[dict[str, Any]] = []
    max_len = max((len(per_source_results.get(src, ())) for src in sources_order), default=0)
    for idx in range(max_len):
        for src in sources_order:
            items = per_source_results.get(src, ())
            if idx < len(items):
                ordered_incoming.append(items[idx])

    merged: list[dict[str, Any] | None] = []
    key_to_idx: dict[tuple[str, str], int] = {}

    for rec in ordered_incoming:
        keys = _record_keys(rec)
        matched_indices: list[int] = []
        for key in keys:
            cand_idx = key_to_idx.get(key)
            if cand_idx is None or cand_idx in matched_indices:
                continue
            cand = merged[cand_idx]
            if cand is None:
                continue
            if key[0] in ("arxiv", "doi") or not _has_identifier_conflict(cand, rec):
                matched_indices.append(cand_idx)

        if not matched_indices:
            copy_rec = dict(rec)
            copy_rec["authors"] = list(rec.get("authors") or ())
            copy_rec["sources"] = list(rec.get("sources") or ())
            target_idx = len(merged)
            merged.append(copy_rec)
        else:
            target_idx = min(matched_indices)
            target = merged[target_idx]
            assert target is not None
            _merge_records(target, rec)
            for other_idx in sorted(matched_indices):
                if other_idx == target_idx:
                    continue
                other = merged[other_idx]
                if other is not None and not _has_identifier_conflict(target, other):
                    _merge_records(target, other)
                    for other_key in _record_keys(other):
                        if key_to_idx.get(other_key) == other_idx:
                            key_to_idx[other_key] = target_idx
                    merged[other_idx] = None

        final_target = merged[target_idx]
        assert final_target is not None
        for key in _record_keys(final_target):
            key_to_idx.setdefault(key, target_idx)

    return [item for item in merged if item is not None]


def _normalize_sources(sources: list[str] | tuple[str, ...] | None) -> list[str]:
    if sources is None:
        return list(DEFAULT_SOURCES)
    normalized: list[str] = []
    seen: set[str] = set()
    for item in sources:
        for part in str(item).split(","):
            src = part.strip().lower()
            if src and src not in seen:
                seen.add(src)
                normalized.append(src)
    if not normalized:
        raise ValueError("At least one source must be specified")
    invalid = [src for src in normalized if src not in ALL_SOURCES]
    if invalid:
        raise ValueError(
            f"Unsupported source(s): {', '.join(invalid)}. "
            f"Valid sources: {', '.join(ALL_SOURCES)}"
        )
    return normalized


def search_external_literature(
    query: str,
    *,
    sources: list[str] | tuple[str, ...] | None = None,
    limit: int = DEFAULT_LIMIT,
    timeout: float = DEFAULT_TIMEOUT,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """Query scholarly literature APIs in parallel and return deduplicated records."""
    clean_query = _clean_whitespace(query)
    if not clean_query:
        raise ValueError("query must not be empty")
    if isinstance(limit, bool) or not isinstance(limit, int) or not (MIN_LIMIT <= limit <= MAX_LIMIT):
        raise ValueError(f"limit must be an integer between {MIN_LIMIT} and {MAX_LIMIT}")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")

    sources_requested = _normalize_sources(sources)
    per_source_results: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(sources_requested))
    future_to_source: dict[concurrent.futures.Future[list[dict[str, Any]]], str] = {}
    try:
        for src in sources_requested:
            adapter = SOURCE_ADAPTERS[src]
            fut = executor.submit(adapter, clean_query, limit, float(timeout), fetcher)
            future_to_source[fut] = src

        # Allow slight slack over socket timeout so adapter TimeoutError surfaces cleanly
        # while still bounding a hung custom fetcher.
        done, not_done = concurrent.futures.wait(
            future_to_source.keys(),
            timeout=float(timeout) + 0.25,
        )
        for fut in done:
            src = future_to_source[fut]
            try:
                per_source_results[src] = fut.result()
            except Exception as exc:
                errors[src] = str(exc) or type(exc).__name__

        for fut in not_done:
            src = future_to_source[fut]
            fut.cancel()
            errors[src] = f"Timed out after {float(timeout):.1f}s"
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    sources_succeeded = [src for src in sources_requested if src in per_source_results]
    results = _deduplicate_records(per_source_results, sources_succeeded)
    return {
        "query": clean_query,
        "sources_requested": sources_requested,
        "sources_succeeded": sources_succeeded,
        "errors": errors,
        "count": len(results),
        "results": results,
        "hint": (
            "Pass non-PDF html_url values (preferring arXiv HTML, PMC HTML, or landing pages) "
            "to html_fetch.py; do not pass pdf_url to html_fetch."
        ),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Search free external scholarly literature APIs and emit deduplicated JSON."
    )
    parser.add_argument(
        "--query",
        required=True,
        help="Literature search query",
    )
    parser.add_argument(
        "--sources",
        action="append",
        default=None,
        help=(
            "Comma-separated or repeated source names "
            f"(default: {','.join(DEFAULT_SOURCES)}; available: {','.join(ALL_SOURCES)})"
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Max results per source ({MIN_LIMIT}..{MAX_LIMIT}, default: {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Per-source timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        payload = search_external_literature(
            query=args.query,
            sources=args.sources,
            limit=args.limit,
            timeout=args.timeout,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
