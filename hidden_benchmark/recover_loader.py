"""Audit the v1 loader incident. Pass --apply to archive, invalidate and queue."""

import argparse
import ast
import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .daemon import DEFAULT_WORKSPACE_DIR, _load_workspace_config, _resolve_ws_path

REASON = "loader_semantics_v1"


def replaces_learner(source):
    return any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(t, ast.Attribute)
            and t.attr == "CandidateLearner"
            and isinstance(t.value, ast.Name)
            and t.value.id == "candidate"
            for t in node.targets
        )
        for node in ast.parse(source).body
    )


def read(path):
    return json.loads(path.read_bytes())


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        temp.write_bytes(
            data if isinstance(data, bytes) else json.dumps(data, indent=2).encode()
        )
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def audit(conn, repo, artifacts, done):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", repo, "--no-replace-objects", *args]
        )

    refs = dict(
        line.split()
        for line in git(
            "for-each-ref", "--format=%(refname) %(objectname)", "refs/avgrs/benchmarks"
        )
        .decode()
        .splitlines()
    )
    for path in sorted(done.glob("exp_*.json")):
        job = read(path)
        exp = path.stem
        if job["exp_id"] != exp or not re.fullmatch(r"exp_\d+", exp):
            raise ValueError(f"Unexpected done ticket {path}")
        directory = artifacts / exp
        if (directory / "loader_recovery.json").exists():
            continue
        commit = job["commit_hash"]
        if not re.fullmatch("[a-f0-9]{40,64}", commit):
            raise ValueError(f"Invalid commit for {exp}")
        if job.get("source_entry") != "src/candidate.py":
            continue
        telemetry = read(directory / "telemetry.json")
        if (telemetry.get("provenance") or {}).get("loader_version", 1) >= 2:
            continue
        if not replaces_learner(git("cat-file", "blob", commit + ":src/__init__.py")):
            continue
        row = dict(
            conn.execute("SELECT * FROM experiments WHERE exp_id=?", (exp,)).fetchone()
        )
        verdict = read(directory / "verification.json")
        if not (
            job.get("source_version") == 2
            and job["approval_mode"] == "verifier"
            and refs.get("refs/avgrs/benchmarks/" + commit) == commit
            and verdict.get("approved") is True
            and all(
                verdict.get(k) == job[k]
                for k in ("exp_id", "commit_hash", "source_entry")
            )
            and row["commit_hash"] == telemetry["commit_hash"] == commit
            and row["status"]
            == telemetry["status"]
            in {"COMPLETED", "FAILED", "ABORTED"}
            and telemetry["experiment_id"] == exp
            and telemetry["benchmark_mode"] == "real"
            and telemetry["run_id"] == job["run_id"]
            and re.fullmatch("[a-f0-9]{32}", job["run_id"])
        ):
            raise ValueError(f"Inconsistent historical evidence for {exp}")
        yield job, row


def recover(workspace: Path, apply=False):
    ws = workspace.resolve()
    cfg = _load_workspace_config(ws)

    def location(key, default):
        return _resolve_ws_path(ws, cfg, key, default)

    db = location("db_path", "state/state.db")
    repo = location("workspace_dir", "workspace")
    artifacts = location("experiments_artifacts_dir", "state/artifacts/experiments")
    done = location("queue_done_dir", "state/queue/done")
    pending = location("queue_pending_dir", "state/queue/pending")
    recovery = pending.parent / "recovery"
    if not db.is_file() or not done.is_dir():
        raise ValueError("No existing benchmark history")
    with closing(
        sqlite3.connect(
            db.as_uri() + ("?mode=rw" if apply else "?mode=ro"), uri=True, timeout=30
        )
    ) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        rows = list(audit(conn, repo, artifacts, done))
        result = {
            "affected": len(rows),
            "statuses": dict(Counter(r["status"] for _, r in rows)),
            "experiments": [j["exp_id"] for j, _ in rows],
        }
        if not apply:
            return result

        for job, row in rows:
            exp = job["exp_id"]
            directory = artifacts / exp
            archive = directory / "runs" / job["run_id"] / REASON
            if (pending / f"{exp}.json").exists() or (
                recovery / f"{exp}.json"
            ).exists():
                raise ValueError(f"Ticket already in flight for {exp}")
            for name in ("telemetry.json", "writeup.md"):
                if (directory / name).is_file():
                    publish(archive / name, (directory / name).read_bytes())
            publish(archive / "ticket.json", (done / f"{exp}.json").read_bytes())
            publish(archive / "experiment.json", row)
            new_id = uuid.uuid4().hex
            stamp = (
                datetime.now(UTC)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
            ticket = dict(
                job,
                run_id=new_id,
                submitted_at=stamp,
                benchmark_priority="low",
                original_run_id=job["run_id"],
                rebenchmark_reason=REASON,
                previous_results_valid=False,
            )
            publish(archive / "replay.json", ticket)
            now = time.time()
            conn.execute(
                """UPDATE synthesis_jobs SET completed_at=?, claim_token=NULL, lease_until=NULL,
                            last_error=? WHERE exp_id=? AND completed_at IS NULL""",
                (now, REASON, exp),
            )
            conn.execute(
                """INSERT INTO synthesis_jobs(run_id,exp_id,commit_hash,created_at,available_at)
                            VALUES (?,?,?,?,?)""",
                (new_id, exp, job["commit_hash"], now, now),
            )
            conn.execute(
                """UPDATE experiments SET status='QUEUED', primary_score=NULL, tier_reached=0,
                            wall_clock_sec=NULL, peak_vram_mb=NULL, telemetry_path=NULL, updated_at=?
                            WHERE exp_id=?""",
                (stamp, exp),
            )
        conn.commit()

        # If interrupted after commit, rerun --apply to publish the remaining
        # tickets. Only the matching open synthesis run can be resumed.
        published = 0
        for row in conn.execute("""SELECT e.exp_id, j.run_id FROM experiments e JOIN synthesis_jobs j
                USING(exp_id) WHERE e.status='QUEUED' AND j.completed_at IS NULL""").fetchall():
            exp = row["exp_id"]
            target = recovery / f"{exp}.json"
            if target.exists() or (pending / target.name).exists():
                continue
            directory = artifacts / exp
            for path in directory.glob(f"runs/*/{REASON}/replay.json"):
                ticket = read(path)
                if ticket["run_id"] != row["run_id"]:
                    continue
                publish(directory / "loader_recovery.json", ticket)
                for name in ("telemetry.json", "writeup.md"):
                    old = directory / name
                    if (
                        old.exists()
                        and old.read_bytes() == (path.parent / name).read_bytes()
                    ):
                        old.unlink()
                publish(target, ticket)
                published += 1
                break
        result["published"] = published
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE_DIR)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(recover(args.workspace, args.apply), indent=2))
