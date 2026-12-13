---
name: avgrs-literature
description: Search external preprint and paper aggregators via tools/external_search.py and read/cache non-PDF HTML literature and documentation via tools/html_fetch.py.
---

# AVGRS Literature & Documentation Tools

AVGRS provides two stdlib-only tools for searching external literature and reading non-PDF web/paper HTML pages across Antigravity, Codex, and OpenRouter/API workflows.

## 1. External Preprint & Paper Search (`tools/external_search.py`)

Queries free public academic APIs in parallel with per-source error isolation and cross-source deduplication (by normalized `arxiv_id`, lowercase `doi`, or normalized title).

### Supported Aggregators
- `arxiv`: arXiv Atom API (`export.arxiv.org`). Derives `arxiv_id`, `url` (`https://arxiv.org/abs/<id>`), `html_url` (`https://arxiv.org/html/<id>`), and `pdf_url` (`https://arxiv.org/pdf/<id>.pdf`).
- `techrxiv`: IEEE TechRxiv via the Crossref public REST API filtered by DOI prefix `10.36227` (`prefix:10.36227`). Strips JATS XML tags from abstracts.
- `semantic_scholar`: Semantic Scholar Graph API (optionally uses `SEMANTIC_SCHOLAR_API_KEY` if set). Derives `https://arxiv.org/html/<id>` or `https://pmc.ncbi.nlm.nih.gov/articles/PMC<id>/` from external IDs when present.
- `openalex`: OpenAlex Works API. Reconstructs abstracts from inverted indices and derives `html_url` (arXiv HTML or non-PDF landing page).
- `europe_pmc`: Europe PMC REST API (`resultType=core`). Derives `https://pmc.ncbi.nlm.nih.gov/articles/<pmcid>/` or Europe PMC HTML landing pages.
- `crossref`: General Crossref Works API (optional; omitted from the default source list unless requested).

Default sources: `arxiv`, `techrxiv`, `semantic_scholar`, `openalex`, `europe_pmc`.

### Usage
- **Antigravity CLI**:
  ```sh
  python3 tools/external_search.py --query "<keywords>" [--sources arxiv,techrxiv,semantic_scholar,openalex,europe_pmc,crossref] [--limit 5] [--timeout 15.0]
  ```
  `--sources` accepts comma-separated or repeated flags; `--limit` accepts `1..20`. Emits JSON containing `query`, `sources_requested`, `sources_succeeded`, `errors`, `count`, `results`, and `hint`.
- **Codex & API tool**: `search_external_literature` (`query`, optional `sources`, optional `limit`).

> Note: External search results are not automatically inserted into the SQLite `literature` table on search. When writing a proposal, `lit_ids` must still reference existing `lit_id` rows in `state/state.db`, while the researcher can emit reviewed paper summaries in `new_literature` (`title`, `category`, `summary`, `source_ref`) so the workflow persists them into `state/state.db` via `add-lit` (deduplicating matching `source_ref` or `title`) and links them to the experiment automatically.

---

## 2. HTML Literature & Documentation Reader (`tools/html_fetch.py`)

Fetches one or more web pages, strips HTML tags into clean plain text via Python's `HTMLParser`, and serves results through a local read-through cache.

### Strict Non-PDF Guidance
`html_fetch.py` / `fetch_html_pages` is **ONLY useful for pages likely NOT to be PDF**:
- **Never pass `.pdf` URLs or arXiv `/pdf/<id>` links.**
- Both URL pre-checks (rejecting `.pdf` paths and `/pdf/<id>` with `skipped_reason: "likely_pdf"`) and HTTP response checks (rejecting `Content-Type: application/pdf`, non-text binary types, or `%PDF-` body prefixes with `skipped_reason: "non_html_content"`) refuse PDF downloads.
- When given an arXiv `/pdf/<id>` or `/abs/<id>` link, the error includes `suggested_html_url: "https://arxiv.org/html/<id>"`.

### Experimental & Supported HTML URL Patterns
- **arXiv experimental HTML**: `https://arxiv.org/html/<id>` (e.g., `https://arxiv.org/html/2401.12345v1`)
- **PubMed Central (PMC) HTML**: `https://pmc.ncbi.nlm.nih.gov/articles/PMC<id>/`
- **Paper landing pages**: Non-PDF `html_url` values returned by `tools/external_search.py`
- **Technical documentation**: Official HTML docs (e.g., PyTorch, torchvision, NumPy, Python stdlib)

### Usage
- **Antigravity CLI (Researcher / Operator)**:
  ```sh
  python3 tools/html_fetch.py --url "<html_url>" [--url "<html_url_2>" ...] [--max-chars 50000] [--timeout 20.0] [--force-refresh]
  ```
  Supports positional URLs or repeatable `--url` flags (`1..10` URLs per invocation), optional `--workspace`, `--db`, `--cache-dir`, and SSRF protections (allows only `http`/`https` public targets and safe redirects; caps raw HTML downloads at `5 MiB`).
- **Codex, API and ACP** support `fetch_html_pages` with 1 to 5 URLs. Set `max_chars` between 500 and 5,242,880 per URL. The default is 50,000. For a large response, pass `next_cursor` to `read_tool_page` within the same turn. Pages count against the turn's call and character budgets. A cursor only covers the text extracted by the original request.

Tag stripping removes `<script>`, `<style>`, `<noscript>`, `<svg>`, `<template>`, and `<iframe>` subtrees, extracts `<title>`, inserts clean newlines around block tags, unescapes HTML entities, preserves non-fragment `<a href="...">` links inline as Markdown `[label](url)` (resolved against the page URL) for traversing references and docs, and truncates text cleanly at `max_chars` (default `50000`).

---

## 3. Read-Through Cache Architecture

Fetched pages are cached locally before future network fetches:
1. **Cache Lookup**: `html_fetch.py` checks `state/state.db` (`html_cache` table via `db_cli.get_cached_html`) using both the exact URL and its `normalized_url` (whitespace and `#fragment` stripped, scheme/host lowercased, default `:80`/`:443` ports removed).
2. **Cache Hit**: If a SQLite entry exists and its local HTML file on disk exists (and `--force-refresh` is not set), `html_fetch.py` reads the raw HTML from disk, runs tag stripping, and returns `cached: true` with **zero network calls**.
3. **Cache Miss / Recovery**: If not cached or the disk file is missing, `html_fetch.py` fetches the page over HTTP(S), validates content type/bytes, atomically writes the raw HTML to `state/artifacts/html_cache/<sha256(normalized_url)[:24]>.html` (configured via `html_cache_dir` in `tools/config.yaml`), and indexes it in `state/state.db` (`html_cache` table via `db_cli.put_cached_html`).
4. **CLI Inspection**: Inspect or manage cache records via `python3 tools/db_cli.py get-html-cache`, `put-html-cache`, and `list-html-cache` (see `avgrs-db`).

---

## 4. Worker Documentation Lookup Usage

During implementation, `avgrs-worker` has scoped read-only internet access exclusively for technical documentation:
- **Legacy Antigravity**: Run `python3 tools/html_fetch.py --url "<doc_url>" [--max-chars <100..100000>]` (or multiple `--url` / bare HTTP(S) URLs). `tools/pre_tool_guard.py` permits **only** this invocation and denies all other shell commands, shell metacharacters (`;`, `&&`, `||`, `|`, backticks, `$(`, `>`, `<`, `&`), `.pdf`/non-HTTP(S) URLs, and override flags (`--db`, `--workspace`, `--cache-dir`, `--force-refresh`).
- **Codex, API and ACP** use `fetch_html_pages` with `urls` and optional `max_chars`.
