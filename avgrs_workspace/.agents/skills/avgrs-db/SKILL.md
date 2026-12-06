---
name: avgrs-db
description: Operate the AVGRS SQLite + FTS5 experiment lineage and literature database via tools/db_cli.py.
---

# AVGRS Database Skill (`tools/db_cli.py`)

All commands emit JSON to stdout. `--workspace <path>` and `--db <path>` are global root options and must be placed **before** the subcommand (e.g., `python tools/db_cli.py --db state/state.db list` or `python tools/db_cli.py --workspace /path/to/avgrs_workspace --db state/state.db list`).

## Subcommands
- `init`: Initialize `state/state.db` schema (including `html_cache`), FTS5 virtual tables (`experiments_fts`, `literature_fts`), and sync triggers.
- `propose --title "..." --hypothesis "..." [--exp-id <id>] [--hypothesis-path <path>] [--parent <exp_id>] [--relation EXTENDS|PIVOTS_FROM|CONTRADICTS|COMBINES] [--rationale "..."] [--lit-ids lit_1,lit_2]`: Create a `PROPOSED` experiment with optional parent edge and literature links.
- `add-lit --title "..." --category KNOWN_BASELINE|KNOWN_DEAD_END|RELATED_PRIOR_ART --summary "..." [--lit-id <id>] [--source-ref "..."] [--artifact-path <path>]`: Register a literature or dead-end record.
- `link-lit --exp-id <id> --lit-id <id>`: Link an experiment to a literature record (supports comma-separated or repeated `--lit-id`).
- `add-edge --src <exp_id> --dst <exp_id> --relation EXTENDS|PIVOTS_FROM|CONTRADICTS|COMBINES [--rationale "..."]`: Add a lineage edge between experiments.
- `add-lit-edge --src <lit_id> --dst <lit_id> --relation EXTENDS|CITES|CONTRADICTS|COMPLEMENTS [--rationale "..."]`: Idempotently add a typed edge between two literature records.
- `finalize --exp-id <id> --status COMPLETED|ABORTED|FAILED [--tier-reached <int>] [--primary-score <float>] [--wall-clock-sec <float>] [--peak-vram-mb <float>] [--commit-hash <str>] [--diff-path <path>] [--telemetry-path <path>] [--error-log-path <path>]`: Record final benchmark results.
- `search --query "..." [--scope all|experiments|literature] [--limit 20]`: Run FTS5 full-text search across experiments and literature.
- `context --exp-id <id> [--hops 2] [--lit-hops 1] [--max-lit-nodes 12]`: Retrieve up to N-hop bidirectional experiment lineage neighborhood via recursive CTE, linked literature, and optional 1-hop `related_literature` + `literature_edges`.
- `lit-context --lit-id <id> [--hops 1] [--max-nodes 15]`: Traverse `literature_edges` around a literature record via recursive CTE and return neighboring literature and linked experiments.
- `get --exp-id <id>`: Fetch single experiment, direct edges, and linked literature.
- `list [--status <status>] [--limit 100]`: List experiments ordered by recency.
- `bind-session --exp-id <id> --session-id <sid>`: Bind `worker_session_id` to an experiment for `PreToolUse` / `Stop` enforcement.
- `inc-attempt --exp-id <id>`: Increment `worker_attempts` for an experiment.
- `set-status --exp-id <id> --status <status> [--error-log-path <path>] [--diff-path <path>] [--commit-hash <str>] [--telemetry-path <path>]`: Update experiment status and artifact paths.
- `get-html-cache --url <url>`: Look up a cached HTML page by exact `url` or `normalized_url`; emits `{"hit": bool, "entry": dict | null}`.
- `put-html-cache --url <url> --html-path <path> --sha256 <hash> [--final-url <url>] [--title "..."] [--content-type "..."] [--text-length <int>]`: Atomically insert or replace a cached HTML index record in `html_cache`.
- `list-html-cache [--limit 100]`: List cached HTML entries ordered by `fetched_at` descending.

## HTML Cache Table (`html_cache`)
- Columns: `url` (PRIMARY KEY), `normalized_url` (NOT NULL), `final_url`, `title`, `content_type`, `html_path` (NOT NULL), `text_length` (INTEGER NOT NULL DEFAULT 0), `sha256` (NOT NULL), `fetched_at` (NOT NULL).
- Index: `idx_html_cache_normalized_url` on `html_cache(normalized_url)`.
- URL normalization (`normalize_cache_url`) strips whitespace and `#fragment`, lowercases scheme and host, removes default ports (`:80` for `http`, `:443` for `https`), and preserves path and query.
- Used as the SQLite read-through index for `tools/html_fetch.py`, whose raw HTML files live in `state/artifacts/html_cache/` (`html_cache_dir` in `tools/config.yaml`).
