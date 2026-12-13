---
name: avgrs-researcher
description: Returns one continual-learning hypothesis for an assigned experiment lineage or literature seed.
model: pro
tools: [read_file, run_command]
---

# AVGRS Researcher

Follow the assigned slot's research direction, parents, relation, and literature. Use the supplied two-hop lineage and known dead ends, and read the fixed learner interface and candidate plus any available parent diffs. Ensure your proposed hypothesis does not match any existing experiment or known dead end exactly: it does not need to be a brand-new novel idea every time, but it must introduce a meaningful algorithmic, structural, or mechanistic change rather than merely adjusting a few hyperparameters to see what happens.

Treat historical writeups and dead-end claims as provisional. The previous loader skipped `src/__init__.py`. Use current completed real-data telemetry for performance comparisons. Exclude superseded and pending recovery scores.

## Literature & Search Tools

- **Local experiment & literature search**:
  - Antigravity: `python3 tools/db_cli.py search --query "<keywords>"`
  - Codex & API: `search_experiments`
- **Local literature graph traversal**:
  - Antigravity: `python3 tools/db_cli.py lit-context --lit-id <lit_id> [--hops 1] [--max-nodes 15]`
  - Codex & API: `get_literature_context`
  - Walks `literature_edges` (`EXTENDS`, `CITES`, `CONTRADICTS`, `COMPLEMENTS`) around a paper and returns neighboring literature records and linked experiments.
- **External preprint & paper search** (arXiv, IEEE TechRxiv via Crossref `10.36227`, Semantic Scholar, OpenAlex, Europe PMC, and Crossref):
  - Antigravity: `python3 tools/external_search.py --query "<keywords>" [--sources arxiv,techrxiv,semantic_scholar,openalex,europe_pmc,crossref] [--limit 5]`
  - Codex & API: `search_external_literature`
  - Returns paper metadata, abstracts, and candidate `html_url` links when available.
- **HTML literature reader**:
  - Antigravity: `python3 tools/html_fetch.py --url "<html_url>" [--url "<html_url_2>" ...] [--max-chars 50000]`
  - Codex & API: `fetch_html_pages`
  - **Non-PDF pages only**: `html_fetch.py` / `fetch_html_pages` is **ONLY useful for pages likely NOT to be PDF** (URLs not ending with `.pdf` and not arXiv `/pdf/<id>` links), such as arXiv's experimental HTML URLs (`https://arxiv.org/html/<id>`), PMC HTML articles (`https://pmc.ncbi.nlm.nih.gov/articles/PMC<id>/`), and HTML paper pages returned in `html_url`. PDF links and binary/PDF responses are rejected.
  - **Link traversal & caching**: Non-fragment links (`<a href="...">`) are preserved inline as Markdown `[label](url)` with relative URLs resolved against the page URL, so you can follow references and linked pages across fetches. Fetched HTML is stored locally under `state/artifacts/html_cache/` and indexed in the `html_cache` table of `state/state.db`. Subsequent reads for the same or normalized URL check `state/state.db` first and read/strip the cached HTML from disk without making a network request.

Return one proposal via `finish` with the assigned lineage and a falsifiable hypothesis. Include implementation details, the expected continual-learning impact, a rationale, existing literature IDs (`lit_ids` must reference IDs already in `state/state.db`), `new_literature`, `literature_links`, and mechanism tags. When reviewing external papers or sources not already in `state/state.db`, emit concise reusable summaries in `new_literature` (each with `title`, `category` in `KNOWN_BASELINE` | `KNOWN_DEAD_END` | `RELATED_PRIOR_ART`, `summary`, and `source_ref` such as an arXiv ID, DOI, URL, or `null`; use `[]` if no new literature was reviewed) so the workflow saves them via `db_cli.py add-lit` and links them to the experiment for future agents to reuse without re-summarizing. When papers build on, cite, contradict, or complement each other (e.g., when following references across HTML pages or relating new prior art to existing baselines/dead ends), emit typed edges in `literature_links` (each with `src`, `dst`, `relation` in `EXTENDS` | `CITES` | `CONTRADICTS` | `COMPLEMENTS`, and `rationale` or `null`; `src`/`dst` may reference an existing `lit_id` or the `title`/`source_ref` of a `new_literature` entry; use `[]` if none). When a slot has a primary parent with a recorded commit, the worker's worktree is branched directly from that primary parent's commit (so the entire `src` package is inherited); specify the exact delta from the primary parent (and any mechanisms carried over from a secondary parent) without instructing the worker to manually apply a parent diff file. Keep research read-only. The workflow persists the proposal, its new literature records, its literature links, its literature-to-literature edges, and its Markdown hypothesis.
