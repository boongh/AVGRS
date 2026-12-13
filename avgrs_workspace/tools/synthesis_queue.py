"""Durable handoff from the benchmark's terminal SQLite record to synthesis."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path

if __package__:
    from ._common import load_config, resolve_path
    from .db_cli import (
        VALID_LIT_RELATIONS,
        get_connection,
        init_db,
        insert_literature,
        insert_literature_edge,
    )
    from .lifecycles.literature import _normalize_source_ref
    from .score_evidence import current_result
    from .worktree_cli import cleanup_worktree
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools._common import load_config, resolve_path
    from tools.db_cli import (
        VALID_LIT_RELATIONS,
        get_connection,
        init_db,
        insert_literature,
        insert_literature_edge,
    )
    from tools.lifecycles.literature import _normalize_source_ref
    from tools.score_evidence import current_result
    from tools.worktree_cli import cleanup_worktree


LEASE_SEC = 120
RETRY_SEC = 30
TERMINAL = "e.status IN ('COMPLETED', 'ABORTED', 'FAILED', 'SYNTHETIC')"
READY = f"""{TERMINAL} AND e.commit_hash = j.commit_hash AND j.completed_at IS NULL
           AND j.available_at <= ? AND (j.lease_until IS NULL OR j.lease_until <= ?)"""


def read_object(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def artifacts_for(root, exp_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", exp_id):
        raise ValueError(f"Invalid experiment ID: {exp_id!r}")
    directory = root / exp_id
    if directory.resolve().parent != root.resolve():
        raise ValueError(f"Artifact directory escapes the experiment root: {exp_id}")
    return directory


class SynthesisQueue:
    def __init__(self, config):
        self.workspace = config["workspace_root"]
        self.db = resolve_path(config, "db_path")
        self.artifacts = resolve_path(config, "experiments_artifacts_dir")
        self.worktrees = resolve_path(config, "worktrees_dir")

    def discover_legacy(self, conn, now):
        # Old verifier-approved jobs may have finished before submissions created synthesis rows.
        rows = conn.execute(f"""
            SELECT e.exp_id, e.commit_hash, e.telemetry_path
            FROM experiments e WHERE {TERMINAL} AND e.commit_hash IS NOT NULL
              AND e.telemetry_path IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM synthesis_jobs j WHERE j.exp_id = e.exp_id)
        """).fetchall()
        for row in rows:
            exp_id = row["exp_id"]
            try:
                directory = artifacts_for(self.artifacts, exp_id)
            except ValueError:
                continue
            if (directory / "writeup.md").exists():
                continue
            telemetry = read_object(self.workspace / row["telemetry_path"])
            approval = read_object(directory / "verification.json")
            if (
                not current_result(directory, telemetry)
                or telemetry.get("approval_mode") == "manual"
                or telemetry.get("experiment_id") != exp_id
                or telemetry.get("commit_hash") != row["commit_hash"]
                or not (telemetry.get("approval_mode") == "verifier"
                        or (approval.get("approved") is True
                            and approval.get("exp_id") == exp_id
                            and approval.get("commit_hash") == row["commit_hash"]))
                or (telemetry.get("benchmark_mode") == "synthetic" and not (self.worktrees / exp_id).exists())
            ):
                continue
            run_id = telemetry.get("run_id")
            if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
                run_id = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (run_id, exp_id, row["commit_hash"], now, now),
            )

    def ready(self):
        init_db(db_path=self.db)
        now = time.time()
        with closing(get_connection(db_path=self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self.discover_legacy(conn, now)
            return [row["exp_id"] for row in conn.execute(f"""
                SELECT j.exp_id, j.run_id, e.telemetry_path FROM synthesis_jobs j JOIN experiments e USING (exp_id)
                WHERE {READY} ORDER BY j.created_at, j.run_id
            """, (now, now)) if self.current_job(row["exp_id"], row)]

    def current_job(self, exp_id, job):
        directory = artifacts_for(self.artifacts, exp_id)
        if not (directory / "loader_recovery.json").exists():
            return True
        telemetry = read_object(self.workspace / (job["telemetry_path"] or directory / "telemetry.json"))
        return telemetry.get("run_id") == job["run_id"] and current_result(directory, telemetry)

    def claim(self, exp_id, *, batch_id=None):
        init_db(db_path=self.db)
        now = time.time()
        with closing(get_connection(db_path=self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"""
                SELECT j.run_id, e.status, e.telemetry_path, origin.batch_id,
                       j.writeup_markdown IS NOT NULL AS saved, ({READY}) AS ready
                FROM synthesis_jobs j JOIN experiments e USING (exp_id)
                LEFT JOIN synthesis_batch_origins origin ON origin.run_id = j.run_id
                WHERE j.exp_id = ? AND j.completed_at IS NULL
            """, (now, now, exp_id)).fetchone()
            if row is None:
                known = conn.execute("""
                    SELECT 1 FROM synthesis_jobs j
                    LEFT JOIN synthesis_batch_origins origin ON origin.run_id = j.run_id
                    WHERE j.exp_id = ? AND (? IS NULL OR origin.batch_id = ?) LIMIT 1
                """, (exp_id, batch_id, batch_id)).fetchone()
                return {"tracked": known is not None}
            if (not row["ready"] or (batch_id is not None and row["batch_id"] != batch_id)
                    or not self.current_job(exp_id, row)):
                return {"tracked": True, "pending": True}
            self.result_path(exp_id, row)
            token = uuid.uuid4().hex
            conn.execute("UPDATE synthesis_jobs SET claim_token = ?, lease_until = ? WHERE run_id = ?",
                         (token, now + LEASE_SEC, row["run_id"]))
            return {"tracked": True, "job": {
                "run_id": row["run_id"], "token": token, "status": row["status"], "saved": bool(row["saved"]),
                "batch_id": row["batch_id"],
            }}

    def update(self, run_id, token, action, payload):
        with closing(get_connection(db_path=self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = conn.execute(f"""
                SELECT j.*, e.telemetry_path FROM synthesis_jobs j JOIN experiments e USING (exp_id)
                WHERE j.run_id = ? AND j.claim_token = ? AND j.completed_at IS NULL
                  AND j.lease_until > ? AND e.commit_hash = j.commit_hash AND {TERMINAL}
            """, (run_id, token, now)).fetchone()
            if row is None or not self.current_job(row["exp_id"], row):
                return {"owned": False}
            if action == "renew":
                conn.execute("UPDATE synthesis_jobs SET lease_until = ? WHERE run_id = ?",
                             (now + LEASE_SEC, run_id))
            elif action == "release":
                conn.execute("""
                    UPDATE synthesis_jobs SET available_at = ?, claim_token = NULL,
                        lease_until = NULL, last_error = ? WHERE run_id = ?
                """, (now + (RETRY_SEC if payload else 0), payload, run_id))
            elif action == "save":
                self.save(conn, row, payload)
            elif action == "finish":
                self.finish(conn, row)
            return {"owned": True}

    def save(self, conn, job, result):
        if job["writeup_markdown"] is not None:
            return
        exp_id = job["exp_id"]
        writeup = ""
        if result is not None:
            writeup = result["writeup_markdown"].strip()
            if not writeup:
                raise ValueError("Synthesis returned an empty writeup")
            writeup += "\n"
            added_by_title = {}
            for item in result["literature"]:
                lit_id = insert_literature(conn, item["title"], item["category"], item["summary"])
                conn.execute("INSERT INTO experiment_literature (exp_id, lit_id) VALUES (?, ?)", (exp_id, lit_id))
                added_by_title[" ".join(item["title"].casefold().split())] = lit_id
            raw_links = result.get("literature_links")
            if isinstance(raw_links, list) and raw_links:
                rows = conn.execute("SELECT lit_id, title, source_ref FROM literature").fetchall()
                lit_ids_set = {str(r["lit_id"]) for r in rows}
                by_ref = {}
                by_title = dict(added_by_title)
                for r in rows:
                    lid = str(r["lit_id"])
                    if ref_key := _normalize_source_ref(r["source_ref"]):
                        by_ref.setdefault(ref_key, lid)
                    if isinstance(r["title"], str) and r["title"].strip():
                        by_title.setdefault(" ".join(r["title"].casefold().split()), lid)
                for entry in raw_links:
                    if not isinstance(entry, dict):
                        continue
                    src = entry.get("src", "").strip() if isinstance(entry.get("src"), str) else ""
                    dst = entry.get("dst", "").strip() if isinstance(entry.get("dst"), str) else ""
                    rel = entry.get("relation", "").strip() if isinstance(entry.get("relation"), str) else ""
                    rat = entry.get("rationale") if isinstance(entry.get("rationale"), str) else None
                    if not src or not dst or rel not in VALID_LIT_RELATIONS:
                        continue
                    src_id = (
                        src if src in lit_ids_set
                        else by_ref.get(_normalize_source_ref(src)) or by_title.get(" ".join(src.casefold().split()))
                    )
                    dst_id = (
                        dst if dst in lit_ids_set
                        else by_ref.get(_normalize_source_ref(dst)) or by_title.get(" ".join(dst.casefold().split()))
                    )
                    if src_id and dst_id and src_id != dst_id:
                        insert_literature_edge(conn, src_id, dst_id, rel, rationale=rat)
        conn.execute("UPDATE synthesis_jobs SET writeup_markdown = ? WHERE run_id = ?", (writeup, job["run_id"]))

    def result_path(self, exp_id, job):
        directory = artifacts_for(self.artifacts, exp_id)
        path = self.workspace / (job["telemetry_path"] or directory / "telemetry.json")
        reported = read_object(path).get("run_id")
        if reported is not None and reported != job["run_id"]:
            raise ValueError(f"Telemetry belongs to a different benchmark run for {exp_id}")
        return path

    def finish(self, conn, job):
        if job["writeup_markdown"] is None:
            raise ValueError("Save the synthesis result before cleanup")
        exp_id = job["exp_id"]
        directory = artifacts_for(self.artifacts, exp_id)
        if job["writeup_markdown"]:
            archive = directory / "runs" / job["run_id"]
            if not archive.resolve().is_relative_to(directory.resolve()):
                raise ValueError(f"Benchmark archive escapes the experiment directory: {exp_id}")
            archive.mkdir(parents=True, exist_ok=True)
            telemetry = self.result_path(exp_id, job)
            if telemetry.is_file():
                publish(archive / "telemetry.json", telemetry.read_bytes())
            content = job["writeup_markdown"].encode("utf-8")
            publish(archive / "writeup.md", content)
            publish(directory / "writeup.md", content)
        cleanup_worktree(exp_id, workspace_root=self.workspace)
        if (self.worktrees / exp_id).exists():
            raise RuntimeError(f"Could not remove worktree for {exp_id}")
        conn.execute("""
            UPDATE synthesis_jobs SET completed_at = ?, claim_token = NULL, lease_until = NULL, last_error = NULL
            WHERE run_id = ?
        """, (time.time(), job["run_id"]))


def publish(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_bytes(data)
        os.replace(staged, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("ready", "claim", "renew", "release", "save", "finish"))
    parser.add_argument("keys", nargs="*")
    parser.add_argument("--batch-id", help="Restrict a claim to jobs submitted by this batch")
    args = parser.parse_args()
    if args.batch_id is not None and args.action != "claim":
        parser.error("--batch-id requires claim")
    queue = SynthesisQueue(load_config())
    if args.action == "ready":
        result = queue.ready()
    elif args.action == "claim":
        result = queue.claim(*args.keys, batch_id=args.batch_id)
    else:
        payload = json.load(sys.stdin) if args.action in ("save", "release") else None
        result = queue.update(*args.keys, args.action, payload)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
