"""SQLite + FTS5 lineage and literature database CLI for AVGRS v0.4."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import load_config, resolve_path, resolve_workspace_root, utc_now_iso  # noqa: E402

VALID_RELATIONS = ("EXTENDS", "PIVOTS_FROM", "CONTRADICTS", "COMBINES")
VALID_LIT_RELATIONS = ("EXTENDS", "CITES", "CONTRADICTS", "COMPLEMENTS")
VALID_LIT_CATEGORIES = ("KNOWN_BASELINE", "KNOWN_DEAD_END", "RELATED_PRIOR_ART")
VALID_STATUSES = (
    "PROPOSED",
    "IN_PROGRESS",
    "IMPL_READY",
    "IMPL_FAILED",
    "QUEUED",
    "RUNNING",
    "COMPLETED",
    "SYNTHETIC",
    "ABORTED",
    "FAILED",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS experiments (
    exp_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    status TEXT NOT NULL,
    worker_attempts INTEGER NOT NULL DEFAULT 0,
    worker_session_id TEXT,
    tier_reached INTEGER NOT NULL DEFAULT 0,
    primary_score REAL,
    wall_clock_sec REAL,
    peak_vram_mb REAL,
    commit_hash TEXT,
    hypothesis_path TEXT,
    diff_path TEXT,
    telemetry_path TEXT,
    error_log_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_exp_id TEXT NOT NULL REFERENCES experiments(exp_id) ON DELETE CASCADE,
    dst_exp_id TEXT NOT NULL REFERENCES experiments(exp_id) ON DELETE CASCADE,
    relation TEXT NOT NULL CHECK(relation IN ('EXTENDS','PIVOTS_FROM','CONTRADICTS','COMBINES')),
    rationale TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src_exp_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst_exp_id);

CREATE TABLE IF NOT EXISTS literature (
    lit_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('KNOWN_BASELINE','KNOWN_DEAD_END','RELATED_PRIOR_ART')),
    summary TEXT NOT NULL,
    source_ref TEXT,
    artifact_path TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_literature (
    exp_id TEXT NOT NULL REFERENCES experiments(exp_id) ON DELETE CASCADE,
    lit_id TEXT NOT NULL REFERENCES literature(lit_id) ON DELETE CASCADE,
    PRIMARY KEY(exp_id, lit_id)
);

CREATE TABLE IF NOT EXISTS literature_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_lit_id TEXT NOT NULL REFERENCES literature(lit_id) ON DELETE CASCADE,
    dst_lit_id TEXT NOT NULL REFERENCES literature(lit_id) ON DELETE CASCADE,
    relation TEXT NOT NULL CHECK(relation IN ('EXTENDS','CITES','CONTRADICTS','COMPLEMENTS')),
    rationale TEXT,
    created_at TEXT NOT NULL,
    CHECK(src_lit_id != dst_lit_id),
    UNIQUE(src_lit_id, dst_lit_id, relation)
);

CREATE INDEX IF NOT EXISTS idx_lit_edges_src ON literature_edges(src_lit_id);
CREATE INDEX IF NOT EXISTS idx_lit_edges_dst ON literature_edges(dst_lit_id);

CREATE TABLE IF NOT EXISTS synthesis_jobs (
    run_id TEXT PRIMARY KEY,
    exp_id TEXT NOT NULL REFERENCES experiments(exp_id) ON DELETE CASCADE,
    commit_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    available_at REAL NOT NULL,
    claim_token TEXT,
    lease_until REAL,
    writeup_markdown TEXT,
    completed_at REAL,
    last_error TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_synthesis_active
    ON synthesis_jobs(exp_id) WHERE completed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_synthesis_experiment ON synthesis_jobs(exp_id);

CREATE TABLE IF NOT EXISTS synthesis_batch_origins (
    run_id TEXT PRIMARY KEY REFERENCES synthesis_jobs(run_id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_revivals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exp_id TEXT NOT NULL REFERENCES experiments(exp_id) ON DELETE CASCADE,
    previous_status TEXT NOT NULL,
    mode TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_experiment_revivals_exp ON experiment_revivals(exp_id);

CREATE VIRTUAL TABLE IF NOT EXISTS experiments_fts USING fts5(
    exp_id UNINDEXED,
    title,
    hypothesis,
    content='experiments',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS experiments_ai AFTER INSERT ON experiments BEGIN
    INSERT INTO experiments_fts(rowid, exp_id, title, hypothesis)
    VALUES (new.rowid, new.exp_id, new.title, new.hypothesis);
END;

CREATE TRIGGER IF NOT EXISTS experiments_ad AFTER DELETE ON experiments BEGIN
    INSERT INTO experiments_fts(experiments_fts, rowid, exp_id, title, hypothesis)
    VALUES ('delete', old.rowid, old.exp_id, old.title, old.hypothesis);
END;

CREATE TRIGGER IF NOT EXISTS experiments_au AFTER UPDATE ON experiments BEGIN
    INSERT INTO experiments_fts(experiments_fts, rowid, exp_id, title, hypothesis)
    VALUES ('delete', old.rowid, old.exp_id, old.title, old.hypothesis);
    INSERT INTO experiments_fts(rowid, exp_id, title, hypothesis)
    VALUES (new.rowid, new.exp_id, new.title, new.hypothesis);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS literature_fts USING fts5(
    lit_id UNINDEXED,
    title,
    summary,
    content='literature',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS literature_ai AFTER INSERT ON literature BEGIN
    INSERT INTO literature_fts(rowid, lit_id, title, summary)
    VALUES (new.rowid, new.lit_id, new.title, new.summary);
END;

CREATE TRIGGER IF NOT EXISTS literature_ad AFTER DELETE ON literature BEGIN
    INSERT INTO literature_fts(literature_fts, rowid, lit_id, title, summary)
    VALUES ('delete', old.rowid, old.lit_id, old.title, old.summary);
END;

CREATE TRIGGER IF NOT EXISTS literature_au AFTER UPDATE ON literature BEGIN
    INSERT INTO literature_fts(literature_fts, rowid, lit_id, title, summary)
    VALUES ('delete', old.rowid, old.lit_id, old.title, old.summary);
    INSERT INTO literature_fts(rowid, lit_id, title, summary)
    VALUES (new.rowid, new.lit_id, new.title, new.summary);
END;

CREATE TABLE IF NOT EXISTS html_cache (
    url TEXT PRIMARY KEY,
    normalized_url TEXT NOT NULL,
    final_url TEXT,
    title TEXT,
    content_type TEXT,
    html_path TEXT NOT NULL,
    text_length INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_html_cache_normalized_url ON html_cache(normalized_url);
"""


def _resolve_db_path(
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> Path:
    if db_path is not None:
        return Path(db_path).resolve()
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    return resolve_path(cfg, "db_path")


def get_connection(
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with foreign keys and busy timeout enabled."""
    target = _resolve_db_path(db_path=db_path, workspace_root=workspace_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently initialize tables, FTS5 virtual tables, and triggers."""
    target = _resolve_db_path(db_path=db_path, workspace_root=workspace_root)
    with closing(get_connection(db_path=target)) as conn, conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    return {"ok": True, "db_path": str(target)}


def _next_id(conn: sqlite3.Connection, table: str, col: str, prefix: str) -> str:
    rows = conn.execute(f"SELECT {col} FROM {table}").fetchall()
    max_num = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for row in rows:
        match = pattern.match(str(row[0]))
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"{prefix}{max_num + 1:04d}"


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def propose_experiment(
    title: str,
    hypothesis: str,
    exp_id: str | None = None,
    hypothesis_path: str | None = None,
    parent: str | None = None,
    relation: str = "EXTENDS",
    rationale: str | None = None,
    lit_ids: list[str] | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
    *,
    secondary_parent: str | None = None,
    unique_title: bool = False,
) -> dict[str, Any]:
    """Insert a proposal, its lineage edges, and literature links atomically."""
    if relation not in VALID_RELATIONS:
        raise ValueError(f"Invalid relation {relation!r}; expected one of {VALID_RELATIONS}")
    if secondary_parent and (relation != "COMBINES" or not parent or parent == secondary_parent):
        raise ValueError("A secondary parent requires COMBINES and a distinct primary parent")
    init_db(db_path=db_path, workspace_root=workspace_root)
    now = utc_now_iso()
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if unique_title:
            normalized = " ".join(title.casefold().split())
            existing_titles = conn.execute("SELECT title FROM experiments")
            if any(" ".join(row[0].casefold().split()) == normalized for row in existing_titles):
                raise ValueError(f"Experiment title already exists: {title}")
        chosen_id = exp_id or _next_id(conn, "experiments", "exp_id", "exp_")
        conn.execute(
            """
            INSERT INTO experiments (
                exp_id, title, hypothesis, status, hypothesis_path, created_at, updated_at
            ) VALUES (?, ?, ?, 'PROPOSED', ?, ?, ?)
            """,
            (chosen_id, title, hypothesis, hypothesis_path, now, now),
        )
        for parent_id in filter(None, (parent, secondary_parent)):
            # Selection can predate an invalidation. Recheck inside the write transaction.
            if conn.execute(
                "SELECT 1 FROM experiments WHERE exp_id = ? AND status IN ('QUEUED', 'RUNNING')",
                (parent_id,),
            ).fetchone():
                raise ValueError(f"Parent {parent_id} is awaiting a benchmark result")
            conn.execute(
                """
                INSERT INTO edges (src_exp_id, dst_exp_id, relation, rationale, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (parent_id, chosen_id, relation, rationale, now),
            )
        for lit_id in lit_ids or []:
            clean_lit = lit_id.strip()
            if clean_lit:
                conn.execute(
                    "INSERT OR IGNORE INTO experiment_literature (exp_id, lit_id) VALUES (?, ?)",
                    (chosen_id, clean_lit),
                )
        conn.commit()
        row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (chosen_id,)).fetchone()
    return dict(row)


def add_literature(
    title: str,
    category: str,
    summary: str,
    lit_id: str | None = None,
    source_ref: str | None = None,
    artifact_path: str | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Insert a literature or known dead-end record."""
    init_db(db_path=db_path, workspace_root=workspace_root)
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        chosen_id = insert_literature(
            conn, title, category, summary, lit_id=lit_id, source_ref=source_ref, artifact_path=artifact_path,
        )
        conn.commit()
        row = conn.execute("SELECT * FROM literature WHERE lit_id = ?", (chosen_id,)).fetchone()
    return dict(row)


def insert_literature(conn, title, category, summary, *, lit_id=None, source_ref=None, artifact_path=None):
    """Insert within the caller's write transaction and return the assigned ID."""
    if category not in VALID_LIT_CATEGORIES:
        raise ValueError(f"Invalid category {category!r}; expected one of {VALID_LIT_CATEGORIES}")
    chosen_id = lit_id or _next_id(conn, "literature", "lit_id", "lit_")
    conn.execute(
        """INSERT INTO literature (lit_id, title, category, summary, source_ref, artifact_path, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (chosen_id, title, category, summary, source_ref, artifact_path, utc_now_iso()),
    )
    return chosen_id


def link_literature(
    exp_id: str,
    lit_ids: list[str] | str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Link an experiment to one or more literature records."""
    items = [lit_ids] if isinstance(lit_ids, str) else list(lit_ids)
    flat_ids: list[str] = []
    for item in items:
        for part in item.split(","):
            if part.strip():
                flat_ids.append(part.strip())
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        for lit_id in flat_ids:
            conn.execute(
                "INSERT OR IGNORE INTO experiment_literature (exp_id, lit_id) VALUES (?, ?)",
                (exp_id, lit_id),
            )
        conn.commit()
    return {"ok": True, "exp_id": exp_id, "linked_lit_ids": flat_ids}


def add_edge(
    src_exp_id: str,
    dst_exp_id: str,
    relation: str,
    rationale: str | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Add a lineage edge between two experiments."""
    if relation not in VALID_RELATIONS:
        raise ValueError(f"Invalid relation {relation!r}; expected one of {VALID_RELATIONS}")
    now = utc_now_iso()
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        cur = conn.execute(
            """
            INSERT INTO edges (src_exp_id, dst_exp_id, relation, rationale, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (src_exp_id, dst_exp_id, relation, rationale, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM edges WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def insert_literature_edge(
    conn: sqlite3.Connection,
    src_lit_id: str,
    dst_lit_id: str,
    relation: str,
    *,
    rationale: str | None = None,
) -> dict[str, Any]:
    """Idempotently insert a literature-to-literature edge within the caller's transaction."""
    if relation not in VALID_LIT_RELATIONS:
        raise ValueError(
            f"Invalid literature relation {relation!r}; expected one of {VALID_LIT_RELATIONS}"
        )
    src = src_lit_id.strip()
    dst = dst_lit_id.strip()
    if not src or not dst:
        raise ValueError("src_lit_id and dst_lit_id must not be empty")
    if src == dst:
        raise ValueError("Cannot link a literature record to itself")
    clean_rationale = rationale.strip() if isinstance(rationale, str) and rationale.strip() else None
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO literature_edges (src_lit_id, dst_lit_id, relation, rationale, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (src, dst, relation, clean_rationale, utc_now_iso()),
    )
    created = cur.rowcount == 1
    if not created and clean_rationale is not None:
        conn.execute(
            """
            UPDATE literature_edges
            SET rationale = ?
            WHERE src_lit_id = ? AND dst_lit_id = ? AND relation = ? AND rationale IS NULL
            """,
            (clean_rationale, src, dst, relation),
        )
    row = conn.execute(
        """
        SELECT * FROM literature_edges
        WHERE src_lit_id = ? AND dst_lit_id = ? AND relation = ?
        """,
        (src, dst, relation),
    ).fetchone()
    result = dict(row)
    result["created"] = created
    return result


def add_literature_edge(
    src_lit_id: str,
    dst_lit_id: str,
    relation: str,
    rationale: str | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently add a typed edge between two literature records."""
    init_db(db_path=db_path, workspace_root=workspace_root)
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        result = insert_literature_edge(
            conn, src_lit_id, dst_lit_id, relation, rationale=rationale
        )
        conn.commit()
    return result


def finalize_experiment(
    exp_id: str,
    status: str,
    tier_reached: int | None = None,
    primary_score: float | None = None,
    wall_clock_sec: float | None = None,
    peak_vram_mb: float | None = None,
    commit_hash: str | None = None,
    diff_path: str | None = None,
    telemetry_path: str | None = None,
    error_log_path: str | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
    *,
    hypothesis_path: str | None = None,
) -> dict[str, Any]:
    """Finalize benchmark outcome and telemetry fields on an experiment."""
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}")
    now = utc_now_iso()
    updates: dict[str, Any] = {"status": status, "updated_at": now}
    optional_fields = {
        "tier_reached": tier_reached,
        "primary_score": primary_score,
        "wall_clock_sec": wall_clock_sec,
        "peak_vram_mb": peak_vram_mb,
        "commit_hash": commit_hash,
        "diff_path": diff_path,
        "telemetry_path": telemetry_path,
        "error_log_path": error_log_path,
        "hypothesis_path": hypothesis_path,
    }
    for key, val in optional_fields.items():
        if val is not None:
            updates[key] = val

    assignments = ", ".join(f"{col} = ?" for col in updates)
    params = [*updates.values(), exp_id]
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        cur = conn.execute(f"UPDATE experiments SET {assignments} WHERE exp_id = ?", params)
        if cur.rowcount == 0:
            raise KeyError(f"Experiment not found: {exp_id}")
        conn.commit()
        row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
    return dict(row)


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_.-]+", query)
    if not tokens:
        return '""'
    return " ".join(f'"{tok}"' for tok in tokens)


def _run_fts_query(
    conn: sqlite3.Connection,
    sql: str,
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(sql, (query, limit)).fetchall()
    except sqlite3.OperationalError:
        safe_q = _sanitize_fts_query(query)
        rows = conn.execute(sql, (safe_q, limit)).fetchall()
    return [dict(r) for r in rows]


def search_db(
    query: str,
    scope: str = "all",
    limit: int = 20,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run FTS5 full-text search across experiments and literature."""
    if scope not in ("all", "experiments", "literature"):
        raise ValueError(f"Invalid scope {scope!r}")
    results: dict[str, Any] = {"query": query, "scope": scope, "experiments": [], "literature": []}
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        if scope in ("all", "experiments"):
            exp_sql = """
                SELECT e.*, bm25(experiments_fts) AS rank
                FROM experiments_fts
                JOIN experiments e ON e.rowid = experiments_fts.rowid
                WHERE experiments_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """
            results["experiments"] = _run_fts_query(conn, exp_sql, query, limit)
        if scope in ("all", "literature"):
            lit_sql = """
                SELECT l.*, bm25(literature_fts) AS rank
                FROM literature_fts
                JOIN literature l ON l.rowid = literature_fts.rowid
                WHERE literature_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """
            results["literature"] = _run_fts_query(conn, lit_sql, query, limit)
    return results


def _expand_literature_neighborhood(
    conn: sqlite3.Connection,
    seed_lit_ids: list[str],
    *,
    lit_hops: int,
    max_lit_nodes: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Expand seed literature IDs along literature_edges up to lit_hops."""
    if lit_hops <= 0 or not seed_lit_ids or max_lit_nodes <= 0:
        return [], []
    clean_seeds = list(dict.fromkeys(str(lid) for lid in seed_lit_ids if lid))
    if not clean_seeds:
        return [], []
    placeholders = ",".join("?" for _ in clean_seeds)
    cte_sql = f"""
    WITH RECURSIVE lit_neighborhood(lit_id, hop, path) AS (
        SELECT lit_id, 0, ',' || lit_id || ','
        FROM literature
        WHERE lit_id IN ({placeholders})
        UNION ALL
        SELECT
            CASE WHEN e.src_lit_id = n.lit_id THEN e.dst_lit_id ELSE e.src_lit_id END,
            n.hop + 1,
            n.path || CASE WHEN e.src_lit_id = n.lit_id THEN e.dst_lit_id ELSE e.src_lit_id END || ','
        FROM lit_neighborhood n
        JOIN literature_edges e ON (e.src_lit_id = n.lit_id OR e.dst_lit_id = n.lit_id)
        WHERE n.hop < ?
          AND instr(
                n.path,
                ',' || (CASE WHEN e.src_lit_id = n.lit_id THEN e.dst_lit_id ELSE e.src_lit_id END) || ','
              ) = 0
    )
    SELECT lit_id, MIN(hop) AS hop
    FROM lit_neighborhood
    GROUP BY lit_id
    ORDER BY hop ASC, lit_id ASC
    """
    try:
        hop_rows = conn.execute(cte_sql, [*clean_seeds, lit_hops]).fetchall()
    except sqlite3.OperationalError:
        return [], []

    seed_set = set(clean_seeds)
    hop_map = {str(r["lit_id"]): int(r["hop"]) for r in hop_rows}
    extra_ids = [lid for lid in hop_map if lid not in seed_set]
    related_lit: list[dict[str, Any]] = []
    if extra_ids:
        extra_ph = ",".join("?" for _ in extra_ids)
        extra_rows = conn.execute(
            f"SELECT * FROM literature WHERE lit_id IN ({extra_ph})",
            extra_ids,
        ).fetchall()
        for row in extra_rows:
            item = dict(row)
            item["hop"] = hop_map[str(item["lit_id"])]
            related_lit.append(item)
        # Prioritize closer hops and KNOWN_DEAD_END warnings before capping.
        related_lit.sort(
            key=lambda r: (
                r["hop"],
                0 if r.get("category") == "KNOWN_DEAD_END" else 1,
                r["lit_id"],
            )
        )
        related_lit = related_lit[:max_lit_nodes]

    all_lit_ids = list(dict.fromkeys([*clean_seeds, *(str(r["lit_id"]) for r in related_lit)]))
    all_ph = ",".join("?" for _ in all_lit_ids)
    try:
        lit_edge_rows = conn.execute(
            f"""
            SELECT * FROM literature_edges
            WHERE src_lit_id IN ({all_ph}) AND dst_lit_id IN ({all_ph})
            ORDER BY id ASC
            """,
            [*all_lit_ids, *all_lit_ids],
        ).fetchall()
    except sqlite3.OperationalError:
        lit_edge_rows = []
    return related_lit, [dict(r) for r in lit_edge_rows]


def get_literature_context(
    lit_id: str,
    hops: int = 1,
    max_nodes: int = 15,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Return N-hop bidirectional literature graph neighborhood and linked experiments."""
    if hops < 0:
        raise ValueError("hops must be >= 0")
    if max_nodes < 1:
        raise ValueError("max_nodes must be >= 1")
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        root_row = conn.execute("SELECT * FROM literature WHERE lit_id = ?", (lit_id,)).fetchone()
        if root_row is None:
            raise KeyError(f"Literature not found: {lit_id}")
        neighbors, lit_edges = _expand_literature_neighborhood(
            conn,
            [lit_id],
            lit_hops=hops,
            max_lit_nodes=max(0, max_nodes - 1),
        )
        node_ids = [lit_id, *(str(r["lit_id"]) for r in neighbors)]
        placeholders = ",".join("?" for _ in node_ids)
        exp_rows = conn.execute(
            f"""
            SELECT e.exp_id, e.title, e.status, e.tier_reached, e.primary_score, el.lit_id AS linked_lit_id
            FROM experiment_literature el
            JOIN experiments e ON e.exp_id = el.exp_id
            WHERE el.lit_id IN ({placeholders})
            ORDER BY e.exp_id ASC, el.lit_id ASC
            """,
            node_ids,
        ).fetchall()
    return {
        "root_lit_id": lit_id,
        "max_hops": hops,
        "root": dict(root_row),
        "neighbors": neighbors,
        "edges": lit_edges,
        "linked_experiments": [dict(r) for r in exp_rows],
    }


def get_context(
    exp_id: str,
    hops: int = 2,
    lit_hops: int = 1,
    max_lit_nodes: int = 12,
    top_k: int | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Return N-hop bidirectional experiment lineage neighborhood via recursive CTE.

    When ``top_k`` is set, only the root plus the ``top_k`` best and ``top_k``
    worst scored neighbors (ranked by tier reached, then primary_score) are kept;
    edges and literature are restricted to that subset.
    """
    if top_k is not None and top_k < 0:
        raise ValueError("top_k must be >= 0")
    if hops < 0:
        raise ValueError("hops must be >= 0")
    if lit_hops < 0:
        raise ValueError("lit_hops must be >= 0")
    if max_lit_nodes < 0:
        raise ValueError("max_lit_nodes must be >= 0")
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        root_row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
        if root_row is None:
            raise KeyError(f"Experiment not found: {exp_id}")

        cte_sql = """
        WITH RECURSIVE neighborhood(node_id, hop, path) AS (
            SELECT ?, 0, ',' || ? || ','
            UNION ALL
            SELECT
                CASE WHEN e.src_exp_id = n.node_id THEN e.dst_exp_id ELSE e.src_exp_id END,
                n.hop + 1,
                n.path || CASE WHEN e.src_exp_id = n.node_id THEN e.dst_exp_id ELSE e.src_exp_id END || ','
            FROM neighborhood n
            JOIN edges e ON (e.src_exp_id = n.node_id OR e.dst_exp_id = n.node_id)
            WHERE n.hop < ?
              AND instr(
                    n.path,
                    ',' || (CASE WHEN e.src_exp_id = n.node_id THEN e.dst_exp_id ELSE e.src_exp_id END) || ','
                  ) = 0
        )
        SELECT node_id, MIN(hop) AS hop
        FROM neighborhood
        GROUP BY node_id
        ORDER BY hop ASC, node_id ASC
        """
        hop_rows = conn.execute(cte_sql, (exp_id, exp_id, hops)).fetchall()
        hop_map = {str(r["node_id"]): int(r["hop"]) for r in hop_rows}
        node_ids = list(hop_map.keys())
        placeholders = ",".join("?" for _ in node_ids)

        neighbor_rows = conn.execute(
            f"SELECT * FROM experiments WHERE exp_id IN ({placeholders})",
            node_ids,
        ).fetchall()
        neighbors: list[dict[str, Any]] = []
        for row in neighbor_rows:
            item = dict(row)
            if item["exp_id"] != exp_id:
                item["hop"] = hop_map[item["exp_id"]]
                neighbors.append(item)
        omitted_neighbors = 0
        if top_k is not None:
            scored = sorted(
                (n for n in neighbors if n["primary_score"] is not None),
                key=lambda r: (-int(r["tier_reached"] or 0), -float(r["primary_score"]), r["exp_id"]),
            )
            keep = {n["exp_id"] for n in scored[:top_k]}
            keep |= {n["exp_id"] for n in scored[::-1][:top_k]}
            omitted_neighbors = len(neighbors) - len(keep)
            neighbors = [n for n in neighbors if n["exp_id"] in keep]
            node_ids = [exp_id, *(n["exp_id"] for n in neighbors)]
            placeholders = ",".join("?" for _ in node_ids)
        neighbors.sort(key=lambda r: (r["hop"], r["exp_id"]))

        edge_rows = conn.execute(
            f"""
            SELECT * FROM edges
            WHERE src_exp_id IN ({placeholders}) AND dst_exp_id IN ({placeholders})
            ORDER BY id ASC
            """,
            [*node_ids, *node_ids],
        ).fetchall()

        lit_link_rows = conn.execute(
            f"""
            SELECT l.*, el.exp_id AS linked_exp_id
            FROM experiment_literature el
            JOIN literature l ON l.lit_id = el.lit_id
            WHERE el.exp_id IN ({placeholders})
            ORDER BY l.lit_id ASC, el.exp_id ASC
            """,
            node_ids,
        ).fetchall()
        # One entry per paper; repeating the full row per linked experiment
        # previously dominated the payload on heavily-branched seeds.
        lit_by_id: dict[str, dict[str, Any]] = {}
        for r in lit_link_rows:
            row = dict(r)
            linked = row.pop("linked_exp_id")
            item = lit_by_id.setdefault(str(row["lit_id"]), {**row, "linked_exp_ids": []})
            item["linked_exp_ids"].append(linked)
        lit_rows = list(lit_by_id.values())
        seed_lit_ids = list(lit_by_id)
        related_lit, lit_edges = _expand_literature_neighborhood(
            conn,
            seed_lit_ids,
            lit_hops=lit_hops,
            max_lit_nodes=max_lit_nodes,
        )

    return {
        "root_exp_id": exp_id,
        "max_hops": hops,
        "root": dict(root_row),
        "neighbors": neighbors,
        "edges": [dict(r) for r in edge_rows],
        "literature": lit_rows,
        "related_literature": related_lit,
        "literature_edges": lit_edges,
        **({"omitted_neighbors": omitted_neighbors} if top_k is not None else {}),
    }


def get_experiment(
    exp_id: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Get a single experiment along with its direct edges and linked literature."""
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        exp_row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
        if exp_row is None:
            raise KeyError(f"Experiment not found: {exp_id}")
        edges = conn.execute(
            "SELECT * FROM edges WHERE src_exp_id = ? OR dst_exp_id = ? ORDER BY id ASC",
            (exp_id, exp_id),
        ).fetchall()
        lit = conn.execute(
            """
            SELECT l.* FROM literature l
            JOIN experiment_literature el ON el.lit_id = l.lit_id
            WHERE el.exp_id = ?
            ORDER BY l.lit_id ASC
            """,
            (exp_id,),
        ).fetchall()
    return {
        "experiment": dict(exp_row),
        "edges": [dict(e) for e in edges],
        "literature": [dict(item) for item in lit],
    }


def get_experiment_by_session(
    session_id: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Lookup experiment bound to a worker session ID."""
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        row = conn.execute(
            "SELECT * FROM experiments WHERE worker_session_id = ?",
            (session_id,),
        ).fetchone()
    return _row_to_dict(row)


def bind_session(
    exp_id: str,
    session_id: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Bind a worker session ID uniquely to an experiment."""
    now = utc_now_iso()
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        conn.execute(
            "UPDATE experiments SET worker_session_id = NULL, updated_at = ? WHERE worker_session_id = ?",
            (now, session_id),
        )
        cur = conn.execute(
            "UPDATE experiments SET worker_session_id = ?, updated_at = ? WHERE exp_id = ?",
            (session_id, now, exp_id),
        )
        if cur.rowcount == 0:
            raise KeyError(f"Experiment not found: {exp_id}")
        conn.commit()
        row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
    return dict(row)


def increment_attempt(
    exp_id: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> int:
    """Increment worker_attempts for exp_id and return the updated count."""
    now = utc_now_iso()
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        cur = conn.execute(
            "UPDATE experiments SET worker_attempts = worker_attempts + 1, updated_at = ? WHERE exp_id = ?",
            (now, exp_id),
        )
        if cur.rowcount == 0:
            raise KeyError(f"Experiment not found: {exp_id}")
        conn.commit()
        row = conn.execute(
            "SELECT worker_attempts FROM experiments WHERE exp_id = ?",
            (exp_id,),
        ).fetchone()
    return int(row["worker_attempts"])


def reopen_for_revision(
    exp_id: str,
    commit_hash: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> bool:
    """Reopen the reviewed revision and allow a fresh worker session to claim it."""
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn, conn:
        updated = conn.execute(
            """UPDATE experiments
               SET status = 'IN_PROGRESS', worker_session_id = NULL, updated_at = ?
               WHERE exp_id = ? AND status = 'IMPL_READY' AND commit_hash = ?""",
            (utc_now_iso(), exp_id, commit_hash),
        )
        return updated.rowcount == 1


def reopen_for_retry(
    exp_id: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Reopen an IMPL_FAILED experiment for direct worker retry and record the revival."""
    init_db(db_path=db_path, workspace_root=workspace_root)
    now = utc_now_iso()
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status FROM experiments WHERE exp_id = ?",
            (exp_id,),
        ).fetchone()
        if row is None or row["status"] != "IMPL_FAILED":
            return {
                "reopened": False,
                "exp_id": exp_id,
                "status": row["status"] if row is not None else None,
            }
        parent = conn.execute(
            "SELECT src_exp_id FROM edges WHERE dst_exp_id = ? ORDER BY id ASC LIMIT 1",
            (exp_id,),
        ).fetchone()
        parent_exp_id = str(parent["src_exp_id"]) if parent is not None else None
        if conn.execute(
            "SELECT 1 FROM experiments WHERE exp_id = ? AND status IN ('QUEUED', 'RUNNING')",
            (parent_exp_id,),
        ).fetchone():
            return {"reopened": False, "exp_id": exp_id, "status": row["status"]}
        conn.execute(
            """
            UPDATE experiments
            SET status = 'IN_PROGRESS',
                worker_attempts = 0,
                worker_session_id = NULL,
                tier_reached = 0,
                primary_score = NULL,
                wall_clock_sec = NULL,
                peak_vram_mb = NULL,
                commit_hash = NULL,
                diff_path = NULL,
                telemetry_path = NULL,
                error_log_path = NULL,
                updated_at = ?
            WHERE exp_id = ? AND status = 'IMPL_FAILED'
            """,
            (now, exp_id),
        )
        conn.execute(
            """
            INSERT INTO experiment_revivals (exp_id, previous_status, mode, created_at)
            VALUES (?, 'IMPL_FAILED', 'direct_worker', ?)
            """,
            (exp_id, now),
        )
        conn.commit()
    return {"reopened": True, "exp_id": exp_id, "parent_exp_id": parent_exp_id}


def clear_impl_failure_tag(
    exp_id: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Remove stale automatic implementation-failure dead-end tags for an experiment."""
    init_db(db_path=db_path, workspace_root=workspace_root)
    expected_title = " ".join(f"{exp_id} implementation failure".casefold().split())
    removed_links: list[str] = []
    deleted_literature: list[str] = []
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT l.lit_id, l.title
            FROM experiment_literature el
            JOIN literature l ON l.lit_id = el.lit_id
            WHERE el.exp_id = ? AND l.category = 'KNOWN_DEAD_END'
            ORDER BY l.lit_id ASC
            """,
            (exp_id,),
        ).fetchall()
        for row in rows:
            normalized_title = " ".join(str(row["title"]).casefold().split())
            if normalized_title != expected_title:
                continue
            lit_id = str(row["lit_id"])
            conn.execute(
                "DELETE FROM experiment_literature WHERE exp_id = ? AND lit_id = ?",
                (exp_id, lit_id),
            )
            removed_links.append(lit_id)
            still_referenced = conn.execute(
                "SELECT 1 FROM experiment_literature WHERE lit_id = ? LIMIT 1",
                (lit_id,),
            ).fetchone()
            if still_referenced is None:
                conn.execute("DELETE FROM literature WHERE lit_id = ?", (lit_id,))
                deleted_literature.append(lit_id)
        conn.execute(
            """
            UPDATE experiments
            SET error_log_path = NULL, updated_at = ?
            WHERE exp_id = ? AND status NOT IN ('IMPL_FAILED', 'FAILED', 'ABORTED')
            """,
            (utc_now_iso(), exp_id),
        )
        conn.commit()
    return {
        "exp_id": exp_id,
        "removed_links": removed_links,
        "deleted_literature": deleted_literature,
    }


def set_status(
    exp_id: str,
    status: str,
    error_log_path: str | None = None,
    diff_path: str | None = None,
    commit_hash: str | None = None,
    telemetry_path: str | None = None,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
    *,
    hypothesis_path: str | None = None,
) -> dict[str, Any]:
    """Update experiment status and optional artifact paths."""
    return finalize_experiment(
        exp_id=exp_id,
        status=status,
        error_log_path=error_log_path,
        diff_path=diff_path,
        commit_hash=commit_hash,
        telemetry_path=telemetry_path,
        hypothesis_path=hypothesis_path,
        db_path=db_path,
        workspace_root=workspace_root,
    )


def list_experiments(
    status: str | None = None,
    limit: int = 100,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List experiments ordered by updated_at descending."""
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM experiments WHERE status = ? ORDER BY updated_at DESC, exp_id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM experiments ORDER BY updated_at DESC, exp_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


def list_all_edges(
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return all lineage edges ordered by ID."""
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        rows = conn.execute("SELECT * FROM edges ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def list_all_literature_edges(
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return all literature-to-literature edges ordered by ID."""
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        try:
            rows = conn.execute("SELECT * FROM literature_edges ORDER BY id ASC").fetchall()
        except sqlite3.OperationalError:
            return []
    return [dict(r) for r in rows]


def list_all_literature(
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return all literature records ordered by lit_id, with linked exp_ids."""
    with get_connection(db_path=db_path, workspace_root=workspace_root) as conn:
        lit_rows = conn.execute("SELECT * FROM literature ORDER BY lit_id ASC").fetchall()
        link_rows = conn.execute(
            "SELECT lit_id, exp_id FROM experiment_literature ORDER BY exp_id ASC"
        ).fetchall()
    links_by_lit: dict[str, list[str]] = {}
    for row in link_rows:
        links_by_lit.setdefault(str(row["lit_id"]), []).append(str(row["exp_id"]))
    out: list[dict[str, Any]] = []
    for row in lit_rows:
        item = dict(row)
        item["linked_exp_ids"] = links_by_lit.get(str(item["lit_id"]), [])
        out.append(item)
    return out


def normalize_cache_url(url: str) -> str:
    """Normalize a URL for cache lookup while preserving path and query."""
    raw = url.strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc
    if netloc:
        userinfo = ""
        hostport = netloc
        if "@" in netloc:
            userinfo, hostport = netloc.rsplit("@", 1)
        host = parts.hostname
        try:
            port = parts.port
            port_valid = True
        except ValueError:
            port = None
            port_valid = False
        if port_valid and host is not None:
            host_norm = host.lower()
            if ":" in host_norm and not host_norm.startswith("["):
                host_norm = f"[{host_norm}]"
            if port is not None and not (
                (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
            ):
                normalized_hostport = f"{host_norm}:{port}"
            else:
                normalized_hostport = host_norm
            netloc = f"{userinfo}@{normalized_hostport}" if "@" in parts.netloc else normalized_hostport
        else:
            hostport_norm = hostport.lower()
            netloc = f"{userinfo}@{hostport_norm}" if "@" in parts.netloc else hostport_norm
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def get_cached_html(
    url: str,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return the newest cached HTML metadata row matching url or normalized_url."""
    init_db(db_path=db_path, workspace_root=workspace_root)
    clean_url = url.strip()
    norm = normalize_cache_url(clean_url)
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        row = conn.execute(
            """
            SELECT * FROM html_cache
            WHERE url = ? OR normalized_url = ?
            ORDER BY fetched_at DESC, rowid DESC
            LIMIT 1
            """,
            (clean_url, norm),
        ).fetchone()
    return _row_to_dict(row)


def put_cached_html(
    url: str,
    html_path: str,
    sha256: str,
    *,
    normalized_url: str | None = None,
    final_url: str | None = None,
    title: str | None = None,
    content_type: str | None = None,
    text_length: int = 0,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically insert or replace an HTML cache metadata row."""
    clean_url = url.strip()
    if not clean_url:
        raise ValueError("url must not be empty")
    if not html_path.strip():
        raise ValueError("html_path must not be empty")
    if not sha256.strip():
        raise ValueError("sha256 must not be empty")
    length_int = int(text_length)
    if length_int < 0:
        raise ValueError("text_length must be >= 0")

    norm = (
        normalized_url.strip()
        if normalized_url is not None and normalized_url.strip()
        else normalize_cache_url(clean_url)
    )
    init_db(db_path=db_path, workspace_root=workspace_root)
    now = utc_now_iso()
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT OR REPLACE INTO html_cache (
                url, normalized_url, final_url, title, content_type,
                html_path, text_length, sha256, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_url,
                norm,
                final_url,
                title,
                content_type,
                html_path,
                length_int,
                sha256,
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM html_cache WHERE url = ?", (clean_url,)).fetchone()
    return dict(row)


def list_cached_html(
    limit: int = 100,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List cached HTML metadata rows ordered by fetched_at descending."""
    if limit < 0:
        raise ValueError("limit must be >= 0")
    init_db(db_path=db_path, workspace_root=workspace_root)
    with closing(get_connection(db_path=db_path, workspace_root=workspace_root)) as conn:
        rows = conn.execute(
            "SELECT * FROM html_cache ORDER BY fetched_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AVGRS SQLite + FTS5 lineage database CLI")
    parser.add_argument("--workspace", help="Override avgrs_workspace root path")
    parser.add_argument("--db", help="Override SQLite DB file path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Initialize database schema and FTS5 triggers")

    p_prop = sub.add_parser("propose", help="Propose a new experiment")
    p_prop.add_argument("--title", required=True)
    p_prop.add_argument("--hypothesis", required=True)
    p_prop.add_argument("--exp-id")
    p_prop.add_argument("--hypothesis-path")
    p_prop.add_argument("--parent")
    p_prop.add_argument("--secondary-parent")
    p_prop.add_argument("--unique-title", action="store_true")
    p_prop.add_argument("--relation", default="EXTENDS", choices=VALID_RELATIONS)
    p_prop.add_argument("--rationale")
    p_prop.add_argument("--lit-ids", action="append", default=[])

    p_lit = sub.add_parser("add-lit", help="Add literature or known dead-end record")
    p_lit.add_argument("--title", required=True)
    p_lit.add_argument("--category", required=True, choices=VALID_LIT_CATEGORIES)
    p_lit.add_argument("--summary", required=True)
    p_lit.add_argument("--lit-id")
    p_lit.add_argument("--source-ref")
    p_lit.add_argument("--artifact-path")

    p_link = sub.add_parser("link-lit", help="Link experiment to literature IDs")
    p_link.add_argument("--exp-id", required=True)
    p_link.add_argument("--lit-id", required=True, action="append")

    p_edge = sub.add_parser("add-edge", help="Add lineage edge")
    p_edge.add_argument("--src", required=True)
    p_edge.add_argument("--dst", required=True)
    p_edge.add_argument("--relation", required=True, choices=VALID_RELATIONS)
    p_edge.add_argument("--rationale")

    p_lit_edge = sub.add_parser("add-lit-edge", help="Add literature-to-literature edge")
    p_lit_edge.add_argument("--src", required=True)
    p_lit_edge.add_argument("--dst", required=True)
    p_lit_edge.add_argument("--relation", required=True, choices=VALID_LIT_RELATIONS)
    p_lit_edge.add_argument("--rationale")

    p_fin = sub.add_parser("finalize", help="Finalize experiment benchmark telemetry")
    p_fin.add_argument("--exp-id", required=True)
    p_fin.add_argument("--status", required=True, choices=VALID_STATUSES)
    p_fin.add_argument("--tier-reached", type=int)
    p_fin.add_argument("--primary-score", type=float)
    p_fin.add_argument("--wall-clock-sec", type=float)
    p_fin.add_argument("--peak-vram-mb", type=float)
    p_fin.add_argument("--commit-hash")
    p_fin.add_argument("--diff-path")
    p_fin.add_argument("--telemetry-path")
    p_fin.add_argument("--error-log-path")

    p_search = sub.add_parser("search", help="FTS5 search across experiments and literature")
    p_search.add_argument("--query", required=True)
    p_search.add_argument("--scope", default="all", choices=("all", "experiments", "literature"))
    p_search.add_argument("--limit", type=int, default=20)

    p_ctx = sub.add_parser("context", help="Query N-hop lineage context via recursive CTE")
    p_ctx.add_argument("--exp-id", required=True)
    p_ctx.add_argument("--hops", type=int, default=2)
    p_ctx.add_argument("--lit-hops", type=int, default=1)
    p_ctx.add_argument("--max-lit-nodes", type=int, default=12)
    p_ctx.add_argument(
        "--top-k",
        type=int,
        default=None,
        help="Keep only the top-k and bottom-k scored neighbors (default: all)",
    )

    p_lit_ctx = sub.add_parser("lit-context", help="Query N-hop literature graph neighborhood")
    p_lit_ctx.add_argument("--lit-id", required=True)
    p_lit_ctx.add_argument("--hops", type=int, default=1)
    p_lit_ctx.add_argument("--max-nodes", type=int, default=15)

    p_get = sub.add_parser("get", help="Get single experiment details")
    p_get.add_argument("--exp-id", required=True)

    p_list = sub.add_parser("list", help="List experiments")
    p_list.add_argument("--status", choices=VALID_STATUSES)
    p_list.add_argument("--limit", type=int, default=100)

    p_bind = sub.add_parser("bind-session", help="Bind worker session ID to experiment")
    p_bind.add_argument("--exp-id", required=True)
    p_bind.add_argument("--session-id", required=True)

    p_inc = sub.add_parser("inc-attempt", help="Increment worker_attempts")
    p_inc.add_argument("--exp-id", required=True)

    p_reopen = sub.add_parser("reopen-for-revision", help="Reopen a reviewed worktree for repair")
    p_reopen.add_argument("--exp-id", required=True)
    p_reopen.add_argument("--commit-hash", required=True)

    p_reopen_retry = sub.add_parser("reopen-for-retry", help="Reopen an IMPL_FAILED experiment for direct worker retry")
    p_reopen_retry.add_argument("--exp-id", required=True)

    p_clear_tag = sub.add_parser("clear-impl-failure-tag", help="Clear stale implementation-failure dead-end tags")
    p_clear_tag.add_argument("--exp-id", required=True)

    p_stat = sub.add_parser("set-status", help="Set experiment status and artifact paths")
    p_stat.add_argument("--exp-id", required=True)
    p_stat.add_argument("--status", required=True, choices=VALID_STATUSES)
    p_stat.add_argument("--error-log-path")
    p_stat.add_argument("--diff-path")
    p_stat.add_argument("--commit-hash")
    p_stat.add_argument("--telemetry-path")

    p_get_html = sub.add_parser("get-html-cache", help="Look up cached HTML metadata by URL")
    p_get_html.add_argument("--url", required=True)

    p_put_html = sub.add_parser("put-html-cache", help="Store or update cached HTML metadata")
    p_put_html.add_argument("--url", required=True)
    p_put_html.add_argument("--html-path", required=True)
    p_put_html.add_argument("--sha256", required=True)
    p_put_html.add_argument("--normalized-url")
    p_put_html.add_argument("--final-url")
    p_put_html.add_argument("--title")
    p_put_html.add_argument("--content-type")
    p_put_html.add_argument("--text-length", type=int, default=0)

    p_list_html = sub.add_parser("list-html-cache", help="List cached HTML metadata entries")
    p_list_html.add_argument("--limit", type=int, default=100)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    kwargs: dict[str, Any] = {"db_path": args.db, "workspace_root": args.workspace}

    try:
        if args.command == "init":
            result: Any = init_db(**kwargs)
        elif args.command == "propose":
            lit_ids: list[str] = []
            for item in args.lit_ids:
                lit_ids.extend(part.strip() for part in item.split(",") if part.strip())
            result = propose_experiment(
                title=args.title,
                hypothesis=args.hypothesis,
                exp_id=args.exp_id,
                hypothesis_path=args.hypothesis_path,
                parent=args.parent,
                secondary_parent=args.secondary_parent,
                unique_title=args.unique_title,
                relation=args.relation,
                rationale=args.rationale,
                lit_ids=lit_ids,
                **kwargs,
            )
        elif args.command == "add-lit":
            result = add_literature(
                title=args.title,
                category=args.category,
                summary=args.summary,
                lit_id=args.lit_id,
                source_ref=args.source_ref,
                artifact_path=args.artifact_path,
                **kwargs,
            )
        elif args.command == "link-lit":
            result = link_literature(exp_id=args.exp_id, lit_ids=args.lit_id, **kwargs)
        elif args.command == "add-edge":
            result = add_edge(
                src_exp_id=args.src,
                dst_exp_id=args.dst,
                relation=args.relation,
                rationale=args.rationale,
                **kwargs,
            )
        elif args.command == "add-lit-edge":
            result = add_literature_edge(
                src_lit_id=args.src,
                dst_lit_id=args.dst,
                relation=args.relation,
                rationale=args.rationale,
                **kwargs,
            )
        elif args.command == "finalize":
            result = finalize_experiment(
                exp_id=args.exp_id,
                status=args.status,
                tier_reached=args.tier_reached,
                primary_score=args.primary_score,
                wall_clock_sec=args.wall_clock_sec,
                peak_vram_mb=args.peak_vram_mb,
                commit_hash=args.commit_hash,
                diff_path=args.diff_path,
                telemetry_path=args.telemetry_path,
                error_log_path=args.error_log_path,
                **kwargs,
            )
        elif args.command == "search":
            result = search_db(query=args.query, scope=args.scope, limit=args.limit, **kwargs)
        elif args.command == "context":
            result = get_context(
                exp_id=args.exp_id,
                hops=args.hops,
                lit_hops=args.lit_hops,
                max_lit_nodes=args.max_lit_nodes,
                top_k=args.top_k,
                **kwargs,
            )
        elif args.command == "lit-context":
            result = get_literature_context(
                lit_id=args.lit_id,
                hops=args.hops,
                max_nodes=args.max_nodes,
                **kwargs,
            )
        elif args.command == "get":
            result = get_experiment(exp_id=args.exp_id, **kwargs)
        elif args.command == "list":
            result = list_experiments(status=args.status, limit=args.limit, **kwargs)
        elif args.command == "bind-session":
            result = bind_session(exp_id=args.exp_id, session_id=args.session_id, **kwargs)
        elif args.command == "inc-attempt":
            attempts = increment_attempt(exp_id=args.exp_id, **kwargs)
            result = {"exp_id": args.exp_id, "worker_attempts": attempts}
        elif args.command == "reopen-for-revision":
            result = {"reopened": reopen_for_revision(args.exp_id, args.commit_hash, **kwargs)}
        elif args.command == "reopen-for-retry":
            result = reopen_for_retry(args.exp_id, **kwargs)
        elif args.command == "clear-impl-failure-tag":
            result = clear_impl_failure_tag(args.exp_id, **kwargs)
        elif args.command == "set-status":
            result = set_status(
                exp_id=args.exp_id,
                status=args.status,
                error_log_path=args.error_log_path,
                diff_path=args.diff_path,
                commit_hash=args.commit_hash,
                telemetry_path=args.telemetry_path,
                **kwargs,
            )
        elif args.command == "get-html-cache":
            entry = get_cached_html(url=args.url, **kwargs)
            result = {"hit": entry is not None, "entry": entry}
        elif args.command == "put-html-cache":
            result = put_cached_html(
                url=args.url,
                html_path=args.html_path,
                sha256=args.sha256,
                normalized_url=args.normalized_url,
                final_url=args.final_url,
                title=args.title,
                content_type=args.content_type,
                text_length=args.text_length,
                **kwargs,
            )
        elif args.command == "list-html-cache":
            result = list_cached_html(limit=args.limit, **kwargs)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except (KeyError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
