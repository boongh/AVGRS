"""Benchmark queue submitter checking host .daemon_heartbeat before queuing jobs."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import AgentError, load_config, resolve_path, resolve_workspace_root, utc_now_iso  # noqa: E402
from tools.db_cli import get_connection, get_experiment, init_db  # noqa: E402
from tools.source_limits import check_sizes, committed_files


def _parse_heartbeat_epoch(hb_path: Path) -> float:
    raw = hb_path.read_text(encoding="utf-8").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for key in ("epoch", "ts", "timestamp"):
                    val = data.get(key)
                    if isinstance(val, (int, float)):
                        return float(val)
                    if isinstance(val, str):
                        try:
                            return float(val)
                        except ValueError:
                            dt = datetime.fromisoformat(val)
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=UTC)
                            return dt.timestamp()
        except json.JSONDecodeError:
            pass
        try:
            return float(raw)
        except ValueError:
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return dt.timestamp()
            except ValueError:
                pass
    return hb_path.stat().st_mtime


def check_daemon_heartbeat(
    workspace_root: str | Path | None = None,
    ttl_sec: float | None = None,
    now_epoch: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify state/queue/.daemon_heartbeat exists and is within heartbeat_ttl_sec."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    hb_path = resolve_path(cfg, "heartbeat_path")
    ttl = float(ttl_sec if ttl_sec is not None else cfg.get("heartbeat_ttl_sec", 120))
    now_ts = float(now_epoch if now_epoch is not None else time.time())

    if not hb_path.is_file():
        return False, {
            "ok": False,
            "error": "daemon_heartbeat_missing",
            "heartbeat_path": str(hb_path),
            "message": "Host GPU benchmark daemon heartbeat file not found; start hidden_benchmark/daemon.py.",
        }

    hb_ts = _parse_heartbeat_epoch(hb_path)
    age_sec = now_ts - hb_ts
    if age_sec > ttl:
        return False, {
            "ok": False,
            "error": "daemon_heartbeat_stale",
            "heartbeat_path": str(hb_path),
            "age_sec": round(age_sec, 3),
            "ttl_sec": ttl,
            "message": f"Host GPU benchmark daemon heartbeat is stale ({age_sec:.1f}s > {ttl:.1f}s).",
        }

    return True, {
        "ok": True,
        "heartbeat_path": str(hb_path),
        "age_sec": round(max(0.0, age_sec), 3),
        "ttl_sec": ttl,
    }


def _git(repo_dir: Path, *args: str) -> str:
    if not (repo_dir / ".git").exists():
        raise ValueError(f"Initialize the candidate Git repository at {repo_dir} first")
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "core.longpaths=true", "--no-replace-objects", "--literal-pathspecs", *args],
        text=True, encoding="utf-8", errors="replace", capture_output=True, check=False,
    )
    if proc.returncode:
        raise ValueError(f"Cannot pin benchmark source: {proc.stderr.strip()}")
    return proc.stdout.strip()


def submit_benchmark(
    exp_id: str,
    hparams: dict[str, Any] | None = None,
    max_tier: int | None = None,
    candidate_path: str | None = None,
    workspace_root: str | Path | None = None,
    force: bool = False,
    approved_commit: str | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Check heartbeat and atomically queue an experiment benchmark job."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    hb_ok, hb_info = check_daemon_heartbeat(workspace_root=ws_root)
    if not hb_ok:
        return hb_info

    pending_dir = resolve_path(cfg, "queue_pending_dir")
    job_path = pending_dir / f"{exp_id}.json"
    if not exp_id or job_path.parent != pending_dir or job_path.stem != exp_id:
        raise ValueError(f"Invalid experiment ID: {exp_id!r}")
    db_path = resolve_path(cfg, "db_path")
    exp_record = get_experiment(exp_id, db_path=db_path)["experiment"]
    if not force and exp_record.get("status") != "IMPL_READY":
        return {
            "ok": False,
            "error": "experiment_not_impl_ready",
            "exp_id": exp_id,
            "status": exp_record.get("status"),
            "message": (
                f"Experiment {exp_id!r} has status {exp_record.get('status')!r}; "
                "must be 'IMPL_READY' before queuing (pass --force to override)."
            ),
        }
    repo = resolve_path(cfg, "workspace_dir")
    worktree = resolve_path(cfg, "worktrees_dir") / exp_id
    source_root = worktree if worktree.is_dir() or exp_record.get("diff_path") else repo
    candidate = source_root / "src" / "candidate.py"
    if candidate_path is not None:
        # The path identifies a Git entry. Its current working-copy bytes are irrelevant.
        candidate = Path(os.path.abspath(ws_root / candidate_path))
        source_root = worktree if candidate.is_relative_to(worktree) else repo
    if not candidate.is_relative_to(source_root / "src") or candidate.suffix != ".py":
        raise ValueError("Candidate must identify a Python file inside the experiment's committed src/")
    source_entry = candidate.relative_to(source_root).as_posix()

    if force:
        if approved_commit:
            raise ValueError("--force and --approved-commit cannot be combined")
        commit_hash = exp_record.get("commit_hash") or _git(source_root, "rev-parse", "--verify", "HEAD")
    else:
        verification = resolve_path(cfg, "experiments_artifacts_dir") / exp_id / "verification.json"
        if not verification.is_file():
            raise ValueError("Verifier approval is missing; obtain a review or use --force for a manual run")
        approval = json.loads(verification.read_text(encoding="utf-8"))
        if (not isinstance(approval, dict) or approval.get("approved") is not True
                or approval.get("exp_id") != exp_id or approval.get("source_entry") != source_entry):
            raise ValueError("No verifier approval for this experiment and source entry")
        commit_hash = approval.get("commit_hash")
        if approved_commit is not None and commit_hash != approved_commit:
            raise ValueError("Verifier approval no longer matches the requested commit")
        if commit_hash != exp_record.get("commit_hash"):
            raise ValueError("Experiment revision has changed since verifier approval; obtain a new review")
        names = ["candidate.diff"]
        if approval.get("review_file"):
            names.append(Path(approval["review_file"]).name)
        for name in names:
            path = verification.parent / name
            if not path.is_file():
                raise ValueError(f"ARTIFACT_READ_FAILED {exp_id}/{name}")
            if (size := path.stat().st_size) > cfg["max_diff_bytes"]:
                raise ValueError(f"DIFF_SIZE_EXCEEDED artifact={exp_id}/{name} actual_bytes={size} "
                                 f"limit_bytes={cfg['max_diff_bytes']}")
    if not isinstance(commit_hash, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit_hash):
        raise ValueError("Benchmark source requires a full Git commit hash")
    if _git(repo, "cat-file", "-t", commit_hash) != "commit":
        raise ValueError("Benchmark source must identify a Git commit")
    files = committed_files(repo, commit_hash)
    check_sizes({name: size for name, (_, size) in files.items()}, cfg["max_source_file_bytes"], cfg["max_repo_bytes"])
    entry = _git(repo, "ls-tree", commit_hash, "--", source_entry)
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise ValueError(f"{source_entry} must be a committed regular file at {commit_hash}")

    pending_dir.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex
    job_payload = {
        "exp_id": exp_id,
        "run_id": run_id,
        "commit_hash": commit_hash,
        "source_version": 2,
        "benchmark_priority": "normal",
        "source_entry": source_entry,
        "approval_mode": "manual" if force else "verifier",
        # An older daemon rejects this as an invalid Python path rather than running live files.
        "candidate_path": None,
        "hparams": dict(hparams or {}),
        "submitted_at": utc_now_iso(),
        "max_tier": int(max_tier if max_tier is not None else cfg.get("default_max_tier", 3)),
    }
    ticket_json = json.dumps(job_payload, indent=2)
    init_db(db_path=db_path)
    with closing(get_connection(db_path=db_path)) as conn, conn:
        # The daemon claims jobs with a DB write, which waits for this transaction.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status, commit_hash FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
        if row is None or (not force and row["status"] != "IMPL_READY"):
            raise ValueError(f"Experiment {exp_id!r} is no longer IMPL_READY")
        if job_path.exists() or row["status"] in {"QUEUED", "RUNNING"}:
            raise ValueError(f"Experiment {exp_id!r} already has a benchmark in flight")
        if conn.execute(
            "SELECT 1 FROM synthesis_jobs WHERE exp_id = ? AND completed_at IS NULL", (exp_id,),
        ).fetchone():
            raise ValueError(f"Experiment {exp_id!r} has pending synthesis or cleanup")
        if row["commit_hash"] != exp_record.get("commit_hash"):
            raise ValueError("Experiment revision changed during submission; retry")
        # Normal cleanup deletes the experiment branch. Retain the object for replays and Git GC.
        _git(repo, "update-ref", f"refs/avgrs/benchmarks/{commit_hash}", commit_hash)
        conn.execute(
            "UPDATE experiments SET status = 'QUEUED', commit_hash = ?, updated_at = ? WHERE exp_id = ?",
            (commit_hash, utc_now_iso(), exp_id),
        )
        if not force:
            now = time.time()
            conn.execute(
                """INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (run_id, exp_id, commit_hash, now, now),
            )
            if batch_id:
                conn.execute("INSERT INTO synthesis_batch_origins VALUES (?, ?)", (run_id, batch_id))
        tmp_path = None
        published = False
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=pending_dir, prefix=f".{exp_id}.", delete=False
            ) as ticket:
                tmp_path = Path(ticket.name)
                ticket.write(ticket_json)
            os.replace(tmp_path, job_path)
            published = True
            conn.commit()
        except (OSError, sqlite3.Error):
            if published:
                job_path.unlink(missing_ok=True)
            raise
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    return {
        "ok": True,
        "job_path": str(job_path.resolve()),
        "job": job_payload,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Submit an IMPL_READY experiment to the host GPU queue")
    parser.add_argument("--workspace", help="Override avgrs_workspace root path")
    parser.add_argument("--exp-id", required=True)
    parser.add_argument("--hparams", default="{}", help="JSON dict of hyperparameters")
    parser.add_argument("--max-tier", type=int)
    parser.add_argument("--candidate-path")
    parser.add_argument("--approved-commit", help="Require the verifier's saved approval for this exact commit")
    parser.add_argument("--batch-id", help="Workflow ID for attribution of deferred synthesis usage")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Queue a committed revision as a manual run without requiring verifier approval or IMPL_READY",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        hparams = json.loads(args.hparams)
        if not isinstance(hparams, dict):
            raise TypeError("--hparams must decode to a JSON object")
        res = submit_benchmark(
            exp_id=args.exp_id,
            hparams=hparams,
            max_tier=args.max_tier,
            candidate_path=args.candidate_path,
            workspace_root=args.workspace,
            force=args.force,
            approved_commit=args.approved_commit,
            batch_id=args.batch_id,
        )
    except (AgentError, TypeError, ValueError, KeyError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1

    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
