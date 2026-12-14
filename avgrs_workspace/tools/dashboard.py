"""Serve the AVGRS live dashboard on the loopback interface."""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import db_cli, html_fetch, token_stats
from tools._common import load_config
from tools.score_evidence import current_result

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/telemetry": ("telemetry.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/overview.css": ("overview.css", "text/css; charset=utf-8"),
    "/telemetry.css": ("telemetry.css", "text/css; charset=utf-8"),
    "/telemetry.js": ("telemetry.js", "text/javascript; charset=utf-8"),
    "/token-stats": ("token-stats.html", "text/html; charset=utf-8"),
    "/token-stats.css": ("token-stats.css", "text/css; charset=utf-8"),
    "/token-stats.js": ("token-stats.js", "text/javascript; charset=utf-8"),
}
EXP_ID = re.compile(r"exp_[0-9]+")
LIT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
RUN_FILE = re.compile(r"[0-9a-f]{32}\.json")
ACTIVE = ("PROPOSED", "IN_PROGRESS", "IMPL_READY", "QUEUED", "RUNNING")
HISTORY_LIMIT = 60
RUN_LIMIT = 20
BRANCH_LIMIT = 100
EDGE_LIMIT = 200
LIT_LIMIT = 50
SYNTH_LIMIT = 20
EVENT_LIMIT = 60
CURVE_LIMIT = 64
MATRIX_LIMIT = 16
RUN_TTL = 120
MAX_CACHED_HTML_BYTES = 5 * 1024 * 1024
MAX_READER_TEXT_CHARS = 500_000

_ARXIV_URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)?(?:arxiv\.org|ar5iv\.labs\.arxiv\.org)/"
    r"(?:abs|pdf|html|e-print)/"
    r"([a-z-]+(?:\.[a-z-]+)?/\d{7}(?:v\d+)?|\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?",
    re.IGNORECASE,
)
_ARXIV_TEXT_RE = re.compile(
    r"\barxiv\s*:\s*([a-z-]+(?:\.[a-z-]+)?/\d{7}(?:v\d+)?|\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?\b",
    re.IGNORECASE,
)
_ARXIV_BARE_RE = re.compile(
    r"^\s*(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?\s*$",
    re.IGNORECASE,
)
_DOI_URL_RE = re.compile(r"https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s?#]+)", re.IGNORECASE)
_DOI_TEXT_RE = re.compile(r"\b(?:doi\s*:\s*)?(10\.\d{4,9}/[^\s,;)\]>\"']+)", re.IGNORECASE)
_PMCID_RE = re.compile(r"\b(PMC\d+)\b", re.IGNORECASE)


def number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    return None


def timestamp(value):
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
            return date.replace(tzinfo=date.tzinfo or UTC).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return number(value)


def age(value, now):
    stamp = timestamp(value)
    return None if stamp is None or stamp > now + 5 or stamp <= 0 else round(max(0, now - stamp), 1)


def short_text(value, limit=120):
    return value[:limit] if isinstance(value, str) else ""


def read_file(path, limit):
    """Read only small regular files from the configured state directories."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular state file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("State file exceeds the read limit")
    return data


def read_object(path, limit):
    payload = json.loads(read_file(path, limit))
    if not isinstance(payload, dict):
        raise TypeError("Expected a JSON object")
    return payload


def daemon_status(path, ttl, now):
    try:
        data = read_file(path, 4096).decode("utf-8").strip()
        if data.startswith("{"):
            payload = json.loads(data)
            stamp = next((payload[key] for key in ("epoch", "ts", "timestamp") if key in payload), None)
        elif data:
            try:
                stamp = float(data)
            except ValueError:
                stamp = data
        else:
            stamp = path.stat().st_mtime  # Older deployments used a touched file.
        elapsed = age(stamp, now)
        if elapsed is None:
            return {"health": "invalid", "age_sec": None}
        return {"health": "stale" if elapsed > ttl else "live", "age_sec": elapsed}
    except FileNotFoundError:
        return {"health": "missing", "age_sec": None}
    except (OSError, ValueError, RecursionError):
        return {"health": "unreadable", "age_sec": None}


def _empty_literature():
    return {"total": 0, "by_category": {}, "items": [], "edges": []}


def _allowed_cache_roots(config):
    paths = config.get("paths", {}) if isinstance(config, dict) else {}
    roots = []
    for key in ("html_cache_dir", "literature_artifacts_dir"):
        val = paths.get(key)
        if val:
            roots.append(Path(val))
    return tuple(roots)


def _safe_http_url(raw):
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 2000:
        return None
    try:
        parsed = urlsplit(text)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return text


def _extract_ref_identifiers(source_ref):
    if not isinstance(source_ref, str) or not source_ref.strip():
        return None, None, None
    text = source_ref.strip()
    arxiv_id = None
    for pattern in (_ARXIV_URL_RE, _ARXIV_TEXT_RE, _ARXIV_BARE_RE):
        match = pattern.search(text)
        if match:
            arxiv_id = match.group(1).strip()
            break

    doi = None
    doi_match = _DOI_URL_RE.search(text) or _DOI_TEXT_RE.search(text)
    if doi_match:
        doi = doi_match.group(1).rstrip(".,;:)]}>\"'")
        if arxiv_id is None and doi.lower().startswith("10.48550/arxiv."):
            arxiv_id = doi.split("10.48550/arxiv.", 1)[1].strip() or None

    pmcid = None
    pmc_match = _PMCID_RE.search(text)
    if pmc_match:
        pmcid = pmc_match.group(1).upper()

    return arxiv_id, doi, pmcid


def _resolve_external_url(source_ref, *, cached_url=None):
    arxiv_id, doi, pmcid = _extract_ref_identifiers(source_ref)
    if arxiv_id:
        return f"https://arxiv.org/pdf/{arxiv_id}.pdf"
    direct = _safe_http_url(source_ref)
    if direct:
        return direct
    if doi:
        return f"https://doi.org/{doi}"
    if pmcid:
        return f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    cached_direct = _safe_http_url(cached_url)
    if cached_direct:
        return cached_direct
    return None


def _external_kind(url):
    if not url:
        return None
    path = urlsplit(url).path.lower()
    if path.endswith(".pdf") or "/pdf/" in path:
        return "pdf"
    return "source"


def _safe_cache_file(raw_path, workspace_root, allowed_roots):
    if not raw_path or not workspace_root or not allowed_roots:
        return None
    raw_text = str(raw_path).strip()
    if not raw_text:
        return None
    try:
        raw = Path(raw_text)
        candidate = raw if raw.is_absolute() else (Path(workspace_root) / raw)
        if not stat.S_ISREG(candidate.lstat().st_mode):
            return None
        resolved = candidate.resolve()
        for root in allowed_roots:
            if resolved.is_relative_to(Path(root).resolve()):
                return resolved
    except (OSError, ValueError):
        return None
    return None


def _load_html_cache_rows(conn):
    try:
        return [
            dict(row)
            for row in conn.execute(
                """SELECT url, normalized_url, final_url, title, content_type,
                          html_path, text_length, fetched_at
                   FROM html_cache
                   ORDER BY fetched_at DESC, rowid DESC"""
            )
        ]
    except sqlite3.OperationalError:
        return []


def _normalize_lookup_text(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _strip_arxiv_version(arxiv_id):
    return re.sub(r"v\d+$", "", arxiv_id, flags=re.IGNORECASE)


def _build_cache_match(row, file_path):
    cached_url = _safe_http_url(row.get("final_url")) or _safe_http_url(row.get("url"))
    return {
        "file_path": file_path,
        "cache_source": "html_cache",
        "cached_url": cached_url,
        "content_type": short_text(row.get("content_type"), 120) or "text/html",
        "fetched_at": short_text(row.get("fetched_at"), 64) or None,
        "cached_title": short_text(row.get("title"), 240) or None,
    }


def _match_html_cache_row(source_ref, title, cache_rows, workspace_root, allowed_roots):
    if not cache_rows or not workspace_root or not allowed_roots:
        return None

    candidate_urls = set()
    ref_url = _safe_http_url(source_ref)
    if ref_url:
        norm = db_cli.normalize_cache_url(ref_url)
        if norm:
            candidate_urls.add(norm)
            candidate_urls.add(norm.rstrip("/"))

    arxiv_id, doi, pmcid = _extract_ref_identifiers(source_ref)
    base_arxiv = _strip_arxiv_version(arxiv_id).lower() if arxiv_id else None
    if arxiv_id:
        for aid in dict.fromkeys((arxiv_id, _strip_arxiv_version(arxiv_id))):
            for tmpl in (
                f"https://arxiv.org/html/{aid}",
                f"https://arxiv.org/abs/{aid}",
                f"https://ar5iv.labs.arxiv.org/html/{aid}",
            ):
                norm = db_cli.normalize_cache_url(tmpl)
                candidate_urls.add(norm)
                candidate_urls.add(norm.rstrip("/"))
    if doi:
        norm_doi = db_cli.normalize_cache_url(f"https://doi.org/{doi.lower()}")
        candidate_urls.add(norm_doi)
    if pmcid:
        pmc_url = db_cli.normalize_cache_url(f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/")
        candidate_urls.add(pmc_url)
        candidate_urls.add(pmc_url.rstrip("/"))

    if candidate_urls or base_arxiv or pmcid:
        for row in cache_rows:
            row_urls = set()
            row_arxivs = set()
            row_pmcids = set()
            for col in ("url", "normalized_url", "final_url"):
                raw_val = row.get(col)
                if not raw_val:
                    continue
                norm_val = db_cli.normalize_cache_url(str(raw_val))
                if norm_val:
                    row_urls.add(norm_val)
                    row_urls.add(norm_val.rstrip("/"))
                r_ax, _, r_pmc = _extract_ref_identifiers(str(raw_val))
                if r_ax:
                    row_arxivs.add(_strip_arxiv_version(r_ax).lower())
                if r_pmc:
                    row_pmcids.add(r_pmc)
            matched = bool(candidate_urls & row_urls)
            if not matched and base_arxiv and base_arxiv in row_arxivs:
                matched = True
            if not matched and pmcid and pmcid in row_pmcids:
                matched = True
            if matched:
                file_path = _safe_cache_file(row.get("html_path"), workspace_root, allowed_roots)
                if file_path is not None:
                    return _build_cache_match(row, file_path)

    if isinstance(source_ref, str) and source_ref.strip() and not ref_url:
        ref_norm = _normalize_lookup_text(source_ref)
        if len(ref_norm) >= 4:
            for row in cache_rows:
                haystacks = (
                    _normalize_lookup_text(row.get("title")),
                    _normalize_lookup_text(row.get("url")),
                    _normalize_lookup_text(row.get("final_url")),
                )
                if any(ref_norm in hay for hay in haystacks if hay):
                    file_path = _safe_cache_file(row.get("html_path"), workspace_root, allowed_roots)
                    if file_path is not None:
                        return _build_cache_match(row, file_path)

    title_norm = _normalize_lookup_text(title)
    if len(title_norm) >= 8:
        for row in cache_rows:
            row_title_norm = _normalize_lookup_text(row.get("title"))
            if not row_title_norm:
                continue
            matched = title_norm == row_title_norm
            if not matched:
                shorter, longer = (
                    (title_norm, row_title_norm)
                    if len(title_norm) <= len(row_title_norm)
                    else (row_title_norm, title_norm)
                )
                if len(shorter) >= 12 and len(shorter.split()) >= 3 and shorter in longer:
                    matched = True
            if matched:
                file_path = _safe_cache_file(row.get("html_path"), workspace_root, allowed_roots)
                if file_path is not None:
                    return _build_cache_match(row, file_path)

    return None


def _resolve_lit_cache(lit_row, cache_rows, workspace_root, allowed_roots):
    art_path = _safe_cache_file(lit_row.get("artifact_path"), workspace_root, allowed_roots)
    if art_path is not None:
        return {
            "file_path": art_path,
            "cache_source": "artifact",
            "cached_url": _safe_http_url(lit_row.get("source_ref")),
            "content_type": "text/html" if art_path.suffix.lower() in (".html", ".htm") else "text/plain",
            "fetched_at": short_text(lit_row.get("created_at"), 64) or None,
            "cached_title": short_text(lit_row.get("title"), 240) or None,
        }
    return _match_html_cache_row(
        lit_row.get("source_ref"),
        lit_row.get("title"),
        cache_rows,
        workspace_root,
        allowed_roots,
    )


def _read_cached_text(match):
    raw_text = read_file(match["file_path"], MAX_CACHED_HTML_BYTES).decode("utf-8", errors="replace")
    is_html = (
        match.get("cache_source") == "html_cache"
        or match["file_path"].suffix.lower() in (".html", ".htm")
        or "html" in (match.get("content_type") or "").lower()
    )
    if is_html:
        parsed_title, plain_text = html_fetch.strip_html_tags(raw_text)
    else:
        parsed_title, plain_text = "", raw_text.strip()
    total_len = len(plain_text)
    if total_len > MAX_READER_TEXT_CHARS:
        return parsed_title, plain_text[:MAX_READER_TEXT_CHARS] + "\n[Truncated]", total_len, True
    return parsed_title, plain_text, total_len, False


def _query_literature(conn, now, *, workspace_root=None, allowed_roots=None):
    try:
        lit_total = conn.execute("SELECT COUNT(*) FROM literature").fetchone()[0]
        lit_by_cat = {
            str(r["category"]): int(r["cnt"])
            for r in conn.execute("SELECT category, COUNT(*) AS cnt FROM literature GROUP BY category")
        }
        lit_rows = conn.execute(
            """SELECT lit_id, title, category, summary, source_ref, artifact_path, created_at
               FROM literature
               ORDER BY created_at DESC, lit_id DESC
               LIMIT ?""",
            (LIT_LIMIT,),
        ).fetchall()
        links_by_lit = {}
        try:
            for link in conn.execute(
                "SELECT lit_id, exp_id FROM experiment_literature ORDER BY exp_id ASC"
            ):
                lid = short_text(link["lit_id"], 30)
                bucket = links_by_lit.setdefault(lid, [])
                if len(bucket) < 20:
                    bucket.append(short_text(link["exp_id"], 30))
        except sqlite3.OperationalError:
            links_by_lit = {}

        lit_edges = []
        edges_by_lit = {}
        try:
            for edge in conn.execute(
                """SELECT id, src_lit_id, dst_lit_id, relation, rationale
                   FROM literature_edges
                   ORDER BY id ASC
                   LIMIT 500"""
            ):
                src_l = short_text(edge["src_lit_id"], 30)
                dst_l = short_text(edge["dst_lit_id"], 30)
                rel = short_text(edge["relation"], 30)
                rat = short_text(edge["rationale"], 300) or None
                lit_edges.append({
                    "id": int(edge["id"]),
                    "src_lit_id": src_l,
                    "dst_lit_id": dst_l,
                    "relation": rel,
                    "rationale": rat,
                })
                out_bucket = edges_by_lit.setdefault(src_l, [])
                if len(out_bucket) < 20:
                    out_bucket.append({
                        "direction": "out",
                        "lit_id": dst_l,
                        "relation": rel,
                        "rationale": rat,
                    })
                in_bucket = edges_by_lit.setdefault(dst_l, [])
                if len(in_bucket) < 20:
                    in_bucket.append({
                        "direction": "in",
                        "lit_id": src_l,
                        "relation": rel,
                        "rationale": rat,
                    })
        except sqlite3.OperationalError:
            lit_edges = []
            edges_by_lit = {}

        cache_rows = _load_html_cache_rows(conn) if workspace_root and allowed_roots else []

        lit_items = []
        for r in lit_rows:
            row_dict = dict(r)
            lid = short_text(row_dict["lit_id"], 30)
            linked_ids = links_by_lit.get(lid, [])
            linked_lit_edges = edges_by_lit.get(lid, [])
            cached = _resolve_lit_cache(row_dict, cache_rows, workspace_root, allowed_roots)
            source_ref = short_text(row_dict.get("source_ref"), 240) or None
            ext_url = _resolve_external_url(
                source_ref,
                cached_url=cached["cached_url"] if cached else None,
            )
            lit_items.append({
                "lit_id": lid,
                "title": short_text(row_dict["title"], 240),
                "category": short_text(row_dict["category"], 30),
                "summary": short_text(row_dict["summary"], 2000),
                "source_ref": source_ref,
                "linked_exp_ids": linked_ids,
                "linked_count": len(linked_ids),
                "linked_lit_edges": linked_lit_edges,
                "age_sec": age(row_dict["created_at"], now),
                "created_at_epoch": timestamp(row_dict["created_at"]),
                "has_cached_text": bool(cached is not None),
                "cache_source": cached["cache_source"] if cached else None,
                "cached_url": cached["cached_url"] if cached else None,
                "external_url": ext_url,
                "external_kind": _external_kind(ext_url),
            })
        return {"total": int(lit_total), "by_category": lit_by_cat, "items": lit_items, "edges": lit_edges}
    except sqlite3.OperationalError:
        return _empty_literature()


def literature_content(config, lit_id):
    if not isinstance(lit_id, str) or not LIT_ID.fullmatch(lit_id):
        return None
    paths = config["paths"]
    db_path = paths["db_path"]
    if not db_path.is_file():
        return None
    workspace_root = config.get("workspace_root")
    allowed_roots = _allowed_cache_roots(config)
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            row = conn.execute(
                """SELECT lit_id, title, category, summary, source_ref, artifact_path, created_at
                   FROM literature WHERE lit_id = ?""",
                (lit_id,),
            ).fetchone()
            if row is None:
                return None
            row_dict = dict(row)
            cache_rows = _load_html_cache_rows(conn) if workspace_root and allowed_roots else []
    except (OSError, sqlite3.Error):
        return None

    cached = _resolve_lit_cache(row_dict, cache_rows, workspace_root, allowed_roots)
    source_ref = short_text(row_dict.get("source_ref"), 240) or None
    ext_url = _resolve_external_url(
        source_ref,
        cached_url=cached["cached_url"] if cached else None,
    )
    payload = {
        "lit_id": short_text(row_dict["lit_id"], 30),
        "title": short_text(row_dict["title"], 240),
        "category": short_text(row_dict["category"], 30),
        "summary": short_text(row_dict["summary"], 2000),
        "source_ref": source_ref,
        "cached": False,
        "cache_source": None,
        "cached_url": None,
        "fetched_at": None,
        "external_url": ext_url,
        "external_kind": _external_kind(ext_url),
        "text": None,
        "text_length": 0,
        "truncated": False,
    }
    if cached is not None:
        try:
            _, text_body, text_length, truncated = _read_cached_text(cached)
            payload.update({
                "cached": True,
                "cache_source": cached["cache_source"],
                "cached_url": cached["cached_url"],
                "fetched_at": cached["fetched_at"],
                "text": text_body,
                "text_length": text_length,
                "truncated": truncated,
            })
        except (OSError, ValueError):
            pass
    return payload


def lookup_cache_text(config, query):
    clean = query.strip() if isinstance(query, str) else ""
    if not clean:
        return {"found": False, "query": ""}
    paths = config["paths"]
    db_path = paths["db_path"]
    if not db_path.is_file():
        return {"found": False, "query": clean}
    workspace_root = config.get("workspace_root")
    allowed_roots = _allowed_cache_roots(config)
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            cache_rows = _load_html_cache_rows(conn)
    except (OSError, sqlite3.Error):
        return {"found": False, "query": clean}

    match = _match_html_cache_row(clean, clean, cache_rows, workspace_root, allowed_roots)
    if match is None:
        return {"found": False, "query": clean}
    try:
        parsed_title, text_body, text_length, truncated = _read_cached_text(match)
    except (OSError, ValueError):
        return {"found": False, "query": clean}

    ext_url = _resolve_external_url(clean, cached_url=match["cached_url"])
    return {
        "found": True,
        "query": clean,
        "title": parsed_title or match["cached_title"] or clean,
        "url": match["cached_url"],
        "final_url": match["cached_url"],
        "fetched_at": match["fetched_at"],
        "external_url": ext_url,
        "external_kind": _external_kind(ext_url),
        "text": text_body,
        "text_length": text_length,
        "truncated": truncated,
    }


def experiment_rows(path):
    values = ", ".join("?" for _ in ACTIVE)
    try:
        path.stat()
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            in_flight = [dict(row) for row in conn.execute(
                "SELECT exp_id, status, updated_at FROM experiments WHERE status IN ('QUEUED', 'RUNNING')",
            )]
            count = conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
            rows = [dict(row) for row in conn.execute(
                f"""SELECT exp_id, title, status, updated_at, worker_attempts, primary_score, tier_reached,
                           wall_clock_sec, peak_vram_mb, telemetry_path IS NOT NULL AS has_telemetry
                    FROM experiments ORDER BY status IN ({values}) DESC, updated_at DESC, exp_id DESC
                    LIMIT ?""",
                (*ACTIVE, HISTORY_LIMIT),
            )]
        return ("ready" if count else "empty"), rows, in_flight, count
    except FileNotFoundError:
        return "missing", [], [], 0
    except (OSError, sqlite3.Error):
        return "unavailable", [], None, None


def _snapshot_db_state(path, now, *, workspace_root=None, allowed_roots=None):
    values = ", ".join("?" for _ in ACTIVE)
    try:
        path.stat()
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            in_flight = [dict(row) for row in conn.execute(
                "SELECT exp_id, status, updated_at FROM experiments WHERE status IN ('QUEUED', 'RUNNING')",
            )]
            count = conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
            rows = [dict(row) for row in conn.execute(
                f"""SELECT exp_id, title, status, updated_at, worker_attempts, primary_score, tier_reached,
                           wall_clock_sec, peak_vram_mb, telemetry_path IS NOT NULL AS has_telemetry
                    FROM experiments ORDER BY status IN ({values}) DESC, updated_at DESC, exp_id DESC
                    LIMIT ?""",
                (*ACTIVE, HISTORY_LIMIT),
            )]
            literature = _query_literature(
                conn,
                now,
                workspace_root=workspace_root,
                allowed_roots=allowed_roots,
            )
        return ("ready" if count else "empty"), rows, in_flight, count, literature
    except FileNotFoundError:
        return "missing", [], [], 0, _empty_literature()
    except (OSError, sqlite3.Error):
        return "unavailable", [], None, None, _empty_literature()


def _pending_paths(directory):
    for queue in (directory, directory.parent / "recovery"):
        if queue != directory and not queue.exists():
            continue
        for path in queue.iterdir():
            if path.suffix == ".json" and EXP_ID.fullmatch(path.stem):
                yield path


def pending_status(directory, jobs, now):
    try:
        pending = {path.stem: path for path in _pending_paths(directory)}
        health = "ready"
    except FileNotFoundError:
        pending, health = {}, "missing"
    except OSError:
        pending, health = None, "unavailable"
    if jobs is None:
        return {"health": health, "waiting": None, "running": None, "running_count": None,
                "oldest_wait_sec": None}

    waiting = [job["exp_id"] for job in jobs if job["status"] == "QUEUED"]
    running = [{"exp_id": job["exp_id"], "age_sec": age(job["updated_at"], now)}
               for job in jobs if job["status"] == "RUNNING"]
    ages = []
    low = 0
    inconsistencies = 0
    if pending is not None:
        inconsistencies = len(pending.keys() - {job["exp_id"] for job in jobs})
        for exp_id in waiting:
            try:
                ticket = read_object(pending[exp_id], 64 * 1024)
                elapsed = age(ticket.get("submitted_at"), now)
                if ticket.get("exp_id") == exp_id and elapsed is not None:
                    ages.append(elapsed)
                    if pending[exp_id].parent != directory or ticket.get("benchmark_priority") == "low":
                        low += 1
                else:
                    inconsistencies += 1
            except (KeyError, OSError, ValueError, TypeError, RecursionError):
                inconsistencies += 1
    return {
        "health": "inconsistent" if inconsistencies else health,
        "waiting": len(waiting),
        "low_priority_waiting": low if len(ages) == len(waiting) else None,
        "running": running[:HISTORY_LIMIT],
        "running_count": len(running),
        "oldest_wait_sec": max(ages) if ages and len(ages) == len(waiting) else None,
    }


def benchmark_mode(row, artifacts):
    if row["status"] == "SYNTHETIC":
        return "synthetic"
    if row["status"] in ACTIVE:
        return None
    if row.pop("has_telemetry") and EXP_ID.fullmatch(row["exp_id"]):
        try:
            directory = artifacts / row["exp_id"]
            if directory.resolve().parent == artifacts.resolve():
                payload = read_object(directory / "telemetry.json", 2 * 1024 * 1024)
                if not current_result(directory, payload):
                    row["primary_score"] = None
                    return "unknown"
                mode = payload.get("benchmark_mode")
                if mode in ("real", "synthetic"):
                    return mode
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        return "unknown"
    return "unknown" if row["status"] in ("COMPLETED", "ABORTED") else None


def swarm_runs(directory, now):
    try:
        entries = []
        invalid = 0
        for path in directory.iterdir():
            if not RUN_FILE.fullmatch(path.name):
                continue
            try:
                entries.append((path.lstat().st_mtime, path))
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return {"health": "missing", "runs": []}
    except OSError:
        return {"health": "unavailable", "runs": []}

    runs = []
    for _, path in sorted(entries, reverse=True)[:RUN_LIMIT]:
        try:
            data = read_object(path, 2 * 1024 * 1024)
            elapsed = age(data.get("heartbeat_at"), now)
            state = data.get("state")
            branches = data.get("branches")
            if (data.get("version") != 1 or data.get("run_id") != path.stem or elapsed is None
                    or state not in ("active", "finished", "failed", "interrupted", "deferred")
                    or not isinstance(branches, list)):
                raise ValueError("Invalid run snapshot")
            runs.append({
                "run_id": path.stem, "harness": short_text(data.get("harness"), 30),
                "mode": short_text(data.get("mode"), 30),
                "evidence_failures": [short_text(msg, 600) for msg in data.get("evidence_failures", [])
                                      if isinstance(msg, str)],
                "phase": short_text(data.get("phase")), "age_sec": elapsed,
                "state": "stale" if state == "active" and elapsed > RUN_TTL else state,
                "started_at": timestamp(data.get("started_at")), "branch_count": len(branches),
                "branches": [
                    {"slot": number(b.get("slot")), "stage": short_text(b.get("stage"), 40),
                     "strategy": short_text(b.get("strategy"), 60), "exp_id": short_text(b.get("exp_id"), 30)}
                    for b in branches[:BRANCH_LIMIT] if isinstance(b, dict)
                ],
            })
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, RecursionError):
            invalid += 1
    runs.sort(key=lambda run: run["state"] != "active")
    return {"health": "partial" if invalid else "ready", "runs": runs, "invalid": invalid}


def _regular_size(path):
    try:
        info = path.lstat()
        return info.st_size if stat.S_ISREG(info.st_mode) else None
    except OSError:
        return None


def _finite_curve(values, limit=CURVE_LIMIT):
    if not isinstance(values, list):
        return []
    out = []
    for item in values[:limit]:
        val = number(item)
        if val is not None:
            out.append(round(float(val), 6))
    return out


def _finite_matrix(matrix, limit=MATRIX_LIMIT):
    if not isinstance(matrix, list):
        return []
    out = []
    for row in matrix[:limit]:
        if not isinstance(row, list):
            return []
        clean = []
        for cell in row[:limit]:
            val = number(cell)
            if val is None:
                return []
            clean.append(round(float(val), 6))
        out.append(clean)
    return out


def _sanitize_telemetry(payload):
    mode = payload.get("benchmark_mode")
    clean_mode = mode if mode in ("real", "synthetic") else "unknown"
    tiers_raw = payload.get("tiers")
    tiers = {}
    if isinstance(tiers_raw, dict):
        for key in ("tier1", "tier2", "tier3"):
            entry = tiers_raw.get(key)
            if not isinstance(entry, dict):
                continue
            tiers[key] = {
                "name": short_text(entry.get("name"), 40) or key.upper(),
                "data_source": short_text(entry.get("data_source"), 30),
                "passed": bool(entry.get("passed")) if isinstance(entry.get("passed"), bool) else None,
                "pass_threshold": number(entry.get("pass_threshold")),
                "epochs_per_task": number(entry.get("epochs_per_task")),
                "avg_accuracy": number(entry.get("avg_accuracy")),
                "bwt": number(entry.get("bwt")),
                "forgetting": number(entry.get("forgetting")),
                "primary_score": number(entry.get("primary_score")),
                "plasticity_drop_task": number(entry.get("plasticity_drop_task")),
                "avg_step_ms": number(entry.get("avg_step_ms")),
                "duration_sec": number(entry.get("duration_sec")),
                "train_loss_curve": _finite_curve(entry.get("train_loss_curve")),
                "eval_loss_curve": _finite_curve(entry.get("eval_loss_curve")),
                "task_accuracy_matrix": _finite_matrix(entry.get("task_accuracy_matrix")),
            }
    return {
        "benchmark_mode": clean_mode,
        "status": short_text(payload.get("status"), 30),
        "abort_reason": short_text(payload.get("abort_reason"), 180) or None,
        "tier_reached": number(payload.get("tier_reached")),
        "primary_score": number(payload.get("primary_score")),
        "wall_clock_sec": number(payload.get("wall_clock_sec")),
        "peak_vram_mb": number(payload.get("peak_vram_mb")),
        "tiers": tiers,
    }


def _inspect_experiment_artifacts(exp_id, artifacts_dir):
    meta = {
        "has_hypothesis": False,
        "hypothesis_bytes": None,
        "has_writeup": False,
        "writeup_bytes": None,
        "has_diff": False,
        "diff_bytes": None,
        "diff_added": 0,
        "diff_removed": 0,
        "has_error_log": False,
        "error_summary": "",
        "has_telemetry": False,
    }
    if not EXP_ID.fullmatch(exp_id):
        return meta, None
    try:
        directory = artifacts_dir / exp_id
        if directory.resolve().parent != artifacts_dir.resolve() or not directory.is_dir():
            return meta, None
    except OSError:
        return meta, None

    hyp_size = _regular_size(directory / "HYPOTHESIS.md")
    if hyp_size is not None:
        meta["has_hypothesis"] = True
        meta["hypothesis_bytes"] = hyp_size

    wup_size = _regular_size(directory / "writeup.md")
    if wup_size is not None:
        meta["has_writeup"] = True
        meta["writeup_bytes"] = wup_size

    diff_path = directory / "candidate.diff"
    diff_size = _regular_size(diff_path)
    if diff_size is not None:
        meta["has_diff"] = True
        meta["diff_bytes"] = diff_size
        if diff_size > 0:
            try:
                diff_text = read_file(diff_path, 256 * 1024).decode("utf-8", errors="replace")
                added = 0
                removed = 0
                for line in diff_text.splitlines():
                    if line.startswith("+") and not line.startswith("+++"):
                        added += 1
                    elif line.startswith("-") and not line.startswith("---"):
                        removed += 1
                meta["diff_added"] = added
                meta["diff_removed"] = removed
            except (OSError, ValueError):
                pass

    err_path = directory / "error.log"
    err_size = _regular_size(err_path)
    if err_size is not None:
        meta["has_error_log"] = True
        if err_size > 0:
            try:
                err_text = read_file(err_path, 16 * 1024).decode("utf-8", errors="replace")
                lines = [ln.strip() for ln in err_text.splitlines() if ln.strip()]
                if lines:
                    meta["error_summary"] = short_text(lines[-1], 180)
            except (OSError, ValueError):
                pass

    tel_path = directory / "telemetry.json"
    telemetry = None
    if _regular_size(tel_path) is not None:
        meta["has_telemetry"] = True
        try:
            payload = read_object(tel_path, 2 * 1024 * 1024)
            if current_result(directory, payload):
                telemetry = _sanitize_telemetry(payload)
        except (OSError, ValueError, TypeError, RecursionError):
            telemetry = None
    return meta, telemetry


def _queue_details(pending_dir, done_dir, now):
    done_count = 0
    try:
        done_count = sum(
            1 for path in done_dir.iterdir()
            if path.suffix == ".json" and EXP_ID.fullmatch(path.stem)
        )
    except FileNotFoundError:
        done_count = 0
    except OSError:
        done_count = None

    tickets = []
    try:
        for path in _pending_paths(pending_dir):
            try:
                ticket = read_object(path, 64 * 1024)
                low = path.parent != pending_dir or ticket.get("benchmark_priority") == "low"
                tickets.append({
                    "benchmark_priority": "low" if low else "normal",
                    "_order": (low, str(ticket.get("submitted_at") or ""), path.stat().st_mtime_ns, path.name),
                    "exp_id": short_text(ticket.get("exp_id"), 30) or path.stem,
                    "age_sec": age(ticket.get("submitted_at"), now),
                    "commit_hash": short_text(ticket.get("commit_hash"), 12),
                })
            except (OSError, ValueError, TypeError, RecursionError):
                tickets.append({"exp_id": path.stem, "age_sec": None, "commit_hash": ""})
    except OSError:
        pass
    tickets.sort(key=lambda item: item.pop("_order", (True, "invalid")))
    return done_count, tickets[:20]


def _worktree_status(worktrees_dir):
    try:
        ids = []
        for path in worktrees_dir.iterdir():
            if not EXP_ID.fullmatch(path.name):
                continue
            try:
                if stat.S_ISDIR(path.lstat().st_mode):
                    ids.append(path.name)
            except OSError:
                continue
        ids.sort()
        return {"active_count": len(ids), "ids": ids[:30]}
    except FileNotFoundError:
        return {"active_count": 0, "ids": []}
    except OSError:
        return {"active_count": None, "ids": []}


def _telemetry_db_snapshot(db_path, now, *, workspace_root=None, allowed_roots=None, queued_ids=()):
    values = ", ".join("?" for _ in ACTIVE)
    empty_db = {
        "health": "missing",
        "experiment_count": 0,
        "status_counts": {},
        "tier_counts": {"0": 0, "1": 0, "2": 0, "3": 0},
        "total_gate_failures": 0,
        "best_score": None,
        "best_exp_id": None,
        "mean_score": None,
        "peak_vram_mb": None,
        "total_wall_clock_sec": 0.0,
    }
    empty_lit = {"total": 0, "by_category": {}, "items": []}
    empty_synth = {"total": 0, "pending": 0, "completed": 0, "errored": 0, "jobs": []}
    try:
        db_path.stat()
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            in_flight = [dict(row) for row in conn.execute(
                "SELECT exp_id, status, updated_at FROM experiments WHERE status IN ('QUEUED', 'RUNNING')",
            )]
            count = conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
            # A long recovery backlog must not crowd all results out of the live history.
            queue_filter = ""
            if queued_ids:
                placeholders = ",".join("?" for _ in queued_ids)
                queue_filter = f"WHERE status != 'QUEUED' OR exp_id IN ({placeholders})"
            rows = [dict(row) for row in conn.execute(
                f"""SELECT exp_id, title, status, created_at, updated_at, worker_attempts,
                           primary_score, tier_reached, wall_clock_sec, peak_vram_mb,
                           commit_hash, telemetry_path IS NOT NULL AS has_telemetry
                    FROM experiments {queue_filter} ORDER BY status IN ({values}) DESC, updated_at DESC, exp_id DESC
                    LIMIT ?""",
                (*queued_ids, *ACTIVE, HISTORY_LIMIT),
            )]
            status_counts = {
                str(r["status"]): int(r["cnt"])
                for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM experiments GROUP BY status")
            }
            tier_counts = {"0": 0, "1": 0, "2": 0, "3": 0}
            for r in conn.execute("SELECT tier_reached, COUNT(*) AS cnt FROM experiments GROUP BY tier_reached"):
                key = str(int(r["tier_reached"])) if r["tier_reached"] is not None else "0"
                tier_counts[key] = int(r["cnt"])

            agg = conn.execute(
                """SELECT COALESCE(SUM(worker_attempts), 0) AS gate_fails,
                          MAX(peak_vram_mb) AS max_vram,
                          COALESCE(SUM(wall_clock_sec), 0.0) AS total_wall
                   FROM experiments"""
            ).fetchone()

            best_row = conn.execute(
                """SELECT exp_id, primary_score, tier_reached FROM experiments
                   WHERE status = 'COMPLETED' AND primary_score IS NOT NULL
                   ORDER BY tier_reached DESC, primary_score DESC LIMIT 1"""
            ).fetchone()
            mean_row = conn.execute(
                """SELECT AVG(primary_score) AS avg_score FROM experiments
                   WHERE status = 'COMPLETED' AND primary_score IS NOT NULL"""
            ).fetchone()

            edges = []
            try:
                for r in conn.execute(
                    """SELECT src_exp_id, dst_exp_id, relation, rationale, created_at
                       FROM edges ORDER BY created_at DESC, id DESC LIMIT ?""",
                    (EDGE_LIMIT,),
                ):
                    edges.append({
                        "src_exp_id": short_text(r["src_exp_id"], 30),
                        "dst_exp_id": short_text(r["dst_exp_id"], 30),
                        "relation": short_text(r["relation"], 24),
                        "rationale": short_text(r["rationale"], 160),
                        "age_sec": age(r["created_at"], now),
                        "created_at_epoch": timestamp(r["created_at"]),
                    })
            except sqlite3.OperationalError:
                edges = []

            literature = _query_literature(
                conn,
                now,
                workspace_root=workspace_root,
                allowed_roots=allowed_roots,
            )

            synthesis = dict(empty_synth)
            try:
                synth_agg = conn.execute(
                    """SELECT COUNT(*) AS total,
                              SUM(CASE WHEN completed_at IS NULL THEN 1 ELSE 0 END) AS pending,
                              SUM(CASE WHEN completed_at IS NOT NULL THEN 1 ELSE 0 END) AS completed,
                              SUM(CASE WHEN last_error IS NOT NULL AND last_error != '' THEN 1 ELSE 0 END) AS errored
                       FROM synthesis_jobs"""
                ).fetchone()
                synth_jobs = [
                    {
                        "run_id": short_text(r["run_id"], 36),
                        "exp_id": short_text(r["exp_id"], 30),
                        "completed": r["completed_at"] is not None,
                        "last_error": short_text(r["last_error"], 140) or None,
                        "age_sec": age(r["completed_at"] or r["created_at"], now),
                        "ts": number(r["completed_at"] or r["created_at"]),
                    }
                    for r in conn.execute(
                        """SELECT run_id, exp_id, created_at, completed_at, last_error
                           FROM synthesis_jobs
                           ORDER BY COALESCE(completed_at, created_at) DESC LIMIT ?""",
                        (SYNTH_LIMIT,),
                    )
                ]
                synthesis = {
                    "total": int(synth_agg["total"] or 0),
                    "pending": int(synth_agg["pending"] or 0),
                    "completed": int(synth_agg["completed"] or 0),
                    "errored": int(synth_agg["errored"] or 0),
                    "jobs": synth_jobs,
                }
            except sqlite3.OperationalError:
                pass

        db_summary = {
            "health": "ready" if count else "empty",
            "experiment_count": int(count),
            "status_counts": status_counts,
            "tier_counts": tier_counts,
            "total_gate_failures": int(agg["gate_fails"] or 0),
            "best_score": number(best_row["primary_score"]) if best_row else None,
            "best_tier": best_row["tier_reached"] if best_row else None,
            "best_composite_score": (
                round(best_row["tier_reached"] - 1 + best_row["primary_score"], 6) if best_row else None
            ),
            "best_exp_id": short_text(best_row["exp_id"], 30) if best_row else None,
            "mean_score": number(mean_row["avg_score"]) if mean_row else None,
            "peak_vram_mb": number(agg["max_vram"]),
            "total_wall_clock_sec": round(float(number(agg["total_wall"]) or 0.0), 2),
        }
        return db_summary, rows, in_flight, edges, literature, synthesis
    except FileNotFoundError:
        return empty_db, [], [], [], empty_lit, empty_synth
    except (OSError, sqlite3.Error):
        unavailable = dict(empty_db)
        unavailable["health"] = "unavailable"
        unavailable["experiment_count"] = None
        return unavailable, [], None, [], empty_lit, empty_synth


def _status_tone(status_text):
    lower = (status_text or "").lower()
    if "fail" in lower or lower == "interrupted":
        return "error"
    if "abort" in lower or "defer" in lower or lower == "stale":
        return "warn"
    if lower in ("active", "running", "completed", "impl_ready", "queued"):
        return "live"
    return "quiet"


def _build_events(experiments, workflows, edges, synthesis, literature, now):
    events = []
    for exp in experiments:
        ts = exp.get("updated_at_epoch") or exp.get("created_at_epoch")
        exp_id = exp["exp_id"]
        st = exp["status"]
        tel = exp.get("telemetry")
        err = exp.get("artifacts", {}).get("error_summary")
        if tel and tel.get("tiers"):
            score_txt = (
                f"score {exp['primary_score']:.4f}"
                if exp.get("primary_score") is not None and exp.get("benchmark_mode") != "synthetic"
                else (exp.get("benchmark_mode") or "bench")
            )
            vram_txt = f" · {exp['peak_vram_mb']:.0f} MB" if exp.get("peak_vram_mb") is not None else ""
            events.append({
                "ts": ts,
                "age_sec": age(ts, now),
                "kind": "TEL",
                "tone": _status_tone(st),
                "ref": exp_id,
                "message": f"{st} · T{exp.get('tier_reached') or 0} · {score_txt}{vram_txt}",
            })
        elif err:
            events.append({
                "ts": ts,
                "age_sec": age(ts, now),
                "kind": "ERR",
                "tone": "error",
                "ref": exp_id,
                "message": f"{st} · {err}",
            })
        else:
            events.append({
                "ts": ts,
                "age_sec": age(ts, now),
                "kind": "EXP",
                "tone": _status_tone(st),
                "ref": exp_id,
                "message": f"{st} · {short_text(exp.get('title'), 84)}",
            })

    for run in workflows.get("runs", []):
        ts = run.get("started_at")
        hb_ts = (now - run["age_sec"]) if run.get("age_sec") is not None else ts
        branch_n = run.get("branch_count", 0)
        branch_lbl = "branch" if branch_n == 1 else "branches"
        events.append({
            "ts": hb_ts,
            "age_sec": run.get("age_sec"),
            "kind": "RUN",
            "tone": _status_tone(run.get("state")),
            "ref": run["run_id"][:8],
            "message": f"{run.get('harness') or 'swarm'} {run.get('mode') or ''} · {run.get('state')} · {run.get('phase') or 'idle'} ({branch_n} {branch_lbl})".strip(),
        })

    for edge in edges[:20]:
        ts = edge.get("created_at_epoch")
        events.append({
            "ts": ts,
            "age_sec": edge.get("age_sec"),
            "kind": "EDGE",
            "tone": "live" if edge["relation"] in ("EXTENDS", "COMBINES") else "warn",
            "ref": edge["dst_exp_id"],
            "message": f"{edge['src_exp_id']} → {edge['relation']} → {edge['dst_exp_id']}",
        })

    for job in synthesis.get("jobs", [])[:15]:
        ts = job.get("ts")
        events.append({
            "ts": ts,
            "age_sec": job.get("age_sec"),
            "kind": "SYNTH",
            "tone": "error" if job.get("last_error") else ("live" if job.get("completed") else "warn"),
            "ref": job["exp_id"],
            "message": job["last_error"] or ("Synthesis writeup saved" if job.get("completed") else "Synthesis queued"),
        })

    for item in literature.get("items", [])[:15]:
        cat = item.get("category") or "LITERATURE"
        lit_tone = "error" if cat == "KNOWN_DEAD_END" else ("live" if cat == "KNOWN_BASELINE" else "quiet")
        events.append({
            "ts": item.get("created_at_epoch"),
            "age_sec": item.get("age_sec"),
            "kind": "LIT",
            "tone": lit_tone,
            "ref": item["lit_id"],
            "message": f"{cat} · {short_text(item.get('title'), 84)}",
        })

    events.sort(key=lambda item: item["ts"] if item["ts"] is not None else -1.0, reverse=True)
    return events[:EVENT_LIMIT]


def telemetry_snapshot(config, now=None):
    now = time.time() if now is None else now
    paths = config["paths"]
    done_count, pending_tickets = _queue_details(paths["queue_pending_dir"], paths["queue_done_dir"], now)
    db_summary, rows, in_flight, edges, literature, synthesis = _telemetry_db_snapshot(
        paths["db_path"],
        now,
        workspace_root=config.get("workspace_root"),
        allowed_roots=_allowed_cache_roots(config),
        queued_ids=[ticket["exp_id"] for ticket in pending_tickets],
    )
    artifacts_dir = paths["experiments_artifacts_dir"]
    best_real_score = None
    best_real_exp = None
    best_real_tier = -1
    real_scores = []

    for row in rows:
        art_meta, tel_obj = _inspect_experiment_artifacts(row["exp_id"], artifacts_dir)
        row["artifacts"] = art_meta
        row["telemetry"] = tel_obj
        if tel_obj is not None:
            row["benchmark_mode"] = tel_obj["benchmark_mode"]
        else:
            row["benchmark_mode"] = benchmark_mode(row, artifacts_dir)
        row.pop("has_telemetry", None)
        row["title"] = short_text(row["title"], 240)
        row["commit_hash"] = short_text(row.get("commit_hash"), 12)
        updated_epoch = timestamp(row.pop("updated_at"))
        created_epoch = timestamp(row.pop("created_at"))
        row["updated_at_epoch"] = updated_epoch
        row["created_at_epoch"] = created_epoch
        row["age_sec"] = age(updated_epoch, now)
        row["created_age_sec"] = age(created_epoch, now)
        for key in ("primary_score", "tier_reached", "worker_attempts", "wall_clock_sec", "peak_vram_mb"):
            row[key] = number(row[key])
        row["composite_score"] = None
        if (
            row["benchmark_mode"] != "synthetic"
            and row["status"] == "COMPLETED"
            and row["primary_score"] is not None
        ):
            real_scores.append(row["primary_score"])
            tier_num = int(row["tier_reached"] or 0)
            if tier_num >= 1:
                row["composite_score"] = round((tier_num - 1) + row["primary_score"], 6)
            if (tier_num, row["primary_score"]) > (best_real_tier, best_real_score if best_real_score is not None else -1.0):
                best_real_tier = tier_num
                best_real_score = row["primary_score"]
                best_real_exp = row["exp_id"]

    if best_real_score is not None and len(rows) == db_summary["experiment_count"]:
        db_summary["best_score"] = best_real_score
        db_summary["best_tier"] = best_real_tier
        db_summary["best_composite_score"] = (
            round((best_real_tier - 1) + best_real_score, 6) if best_real_tier >= 1 else best_real_score
        )
        db_summary["best_exp_id"] = best_real_exp
        db_summary["mean_score"] = round(sum(real_scores) / len(real_scores), 6)
    elif len(rows) == db_summary["experiment_count"]:
        db_summary["best_score"] = None
        db_summary["best_tier"] = None
        db_summary["best_composite_score"] = None
        db_summary["best_exp_id"] = None
        db_summary["mean_score"] = None

    queue = pending_status(paths["queue_pending_dir"], in_flight, now)
    queue["done_count"] = done_count
    queue["pending_tickets"] = pending_tickets

    workflows = swarm_runs(paths["state_dir"] / "runs", now)
    worktrees = _worktree_status(paths["worktrees_dir"])
    events = _build_events(rows, workflows, edges, synthesis, literature, now)

    return {
        "observed_at": now,
        "config": {
            "heartbeat_ttl_sec": number(config.get("heartbeat_ttl_sec")),
            "max_worker_attempts": number(config.get("max_worker_attempts")),
            "vram_cap_fraction": number(config.get("vram_cap_fraction")),
            "min_steps_per_sec": number(config.get("min_steps_per_sec")),
        },
        "database": db_summary,
        "daemon": daemon_status(paths["heartbeat_path"], float(config["heartbeat_ttl_sec"]), now),
        "queue": queue,
        "worktrees": worktrees,
        "workflows": workflows,
        "experiments": rows,
        "edges": edges,
        "literature": literature,
        "synthesis": synthesis,
        "events": events,
    }


def snapshot(config, now=None):
    now = time.time() if now is None else now
    paths = config["paths"]
    database, rows, in_flight, count, literature = _snapshot_db_state(
        paths["db_path"],
        now,
        workspace_root=config.get("workspace_root"),
        allowed_roots=_allowed_cache_roots(config),
    )
    for row in rows:
        row["benchmark_mode"] = benchmark_mode(row, paths["experiments_artifacts_dir"])
        row.pop("has_telemetry", None)
        row["title"] = short_text(row["title"], 240)
        row["age_sec"] = age(row.pop("updated_at"), now)
        for key in ("primary_score", "tier_reached", "worker_attempts", "wall_clock_sec", "peak_vram_mb"):
            row[key] = number(row[key])
    return {
        "observed_at": now,
        "database": {"health": database, "experiment_count": count},
        "daemon": daemon_status(paths["heartbeat_path"], float(config["heartbeat_ttl_sec"]), now),
        "queue": pending_status(paths["queue_pending_dir"], in_flight, now),
        "workflows": swarm_runs(paths["state_dir"] / "runs", now),
        "experiments": rows,
        "literature": literature,
    }


def make_server(config, port):
    asset_dir = Path(__file__).with_name("dashboard")
    assets = {route: ((asset_dir / filename).read_bytes(), mime)
              for route, (filename, mime) in ASSETS.items()}

    class DashboardHandler(BaseHTTPRequestHandler):
        timeout = 10

        def respond(self, status, body, content_type="text/plain; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            host = self.headers.get("Host", "").lower()
            # An SSH tunnel may use a different local port.
            if not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", host):
                self.respond(403, b"Use the local dashboard address.")
                return
            try:
                request = urlsplit(self.path)
            except ValueError:
                self.respond(400, b"Invalid request")
                return
            if request.netloc or request.scheme:
                self.respond(400, b"Invalid request")
            elif request.path == "/api/snapshot":
                body = json.dumps(snapshot(config), allow_nan=False).encode("utf-8")
                self.respond(200, body, "application/json; charset=utf-8")
            elif request.path == "/api/telemetry":
                body = json.dumps(telemetry_snapshot(config), allow_nan=False).encode("utf-8")
                self.respond(200, body, "application/json; charset=utf-8")
            elif request.path == "/api/token-stats":
                params = parse_qs(request.query)
                source = params.get("source", ["auto"])[0]
                batch = params.get("batch", [""])[0]
                before = params.get("before", [""])[0]
                if (source not in {"auto", "live", "sample"} or len(batch) > 64
                        or (before and not re.fullmatch(r"[1-9][0-9]{0,17}", before))):
                    self.respond(400, b"Invalid token stats filters")
                    return
                try:
                    result = token_stats.snapshot(config["paths"]["state_dir"], source=source,
                                                  batch=batch, before=int(before) if before else None)
                    result["shadow_decisions"] = (
                        token_stats.shadow_decisions(config["paths"]["experiments_artifacts_dir"], batch=batch)
                        if result["source"] == "live" else []
                    )
                except (OSError, sqlite3.Error):
                    self.respond(503, b"Token stats are temporarily unavailable")
                    return
                self.respond(200, json.dumps(result, allow_nan=False).encode("utf-8"),
                             "application/json; charset=utf-8")
            elif request.path.startswith("/api/literature/"):
                lit_id = unquote(request.path.removeprefix("/api/literature/"))
                if not LIT_ID.fullmatch(lit_id):
                    err = json.dumps({"error": "Invalid literature ID"}).encode("utf-8")
                    self.respond(400, err, "application/json; charset=utf-8")
                    return
                payload = literature_content(config, lit_id)
                if payload is None:
                    err = json.dumps({"error": "Literature not found"}).encode("utf-8")
                    self.respond(404, err, "application/json; charset=utf-8")
                    return
                body = json.dumps(payload, allow_nan=False).encode("utf-8")
                self.respond(200, body, "application/json; charset=utf-8")
            elif request.path == "/api/cache/lookup":
                q_values = parse_qs(request.query, keep_blank_values=False).get("q", [])
                query_text = q_values[0].strip() if q_values else ""
                if not 1 <= len(query_text) <= 500:
                    err = json.dumps({"error": "Missing or invalid query parameter 'q'"}).encode("utf-8")
                    self.respond(400, err, "application/json; charset=utf-8")
                    return
                body = json.dumps(lookup_cache_text(config, query_text), allow_nan=False).encode("utf-8")
                self.respond(200, body, "application/json; charset=utf-8")
            elif request.path in assets:
                self.respond(200, *assets[request.path])
            else:
                self.respond(404, b"Not found")

        do_HEAD = do_GET

        def log_message(self, *_args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="Path to avgrs_workspace")
    parser.add_argument("--port", type=int, default=8765, help="Local port (default 8765)")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        config = load_config(args.workspace)
        ttl = float(config["heartbeat_ttl_sec"])
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("heartbeat_ttl_sec must be finite and positive")
        with make_server(config, args.port) as server:
            print(f"AVGRS dashboard at http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError) as exc:
        print(f"Dashboard: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
