"""Benchmark queue submitter checking host .daemon_heartbeat before queuing jobs."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import load_config, resolve_path, resolve_workspace_root, utc_now_iso
from tools.db_cli import get_experiment, set_status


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


def _resolve_commit_hash(exp_id: str, exp_row: dict[str, Any], cfg: dict[str, Any]) -> str:
    if exp_row.get("commit_hash"):
        return str(exp_row["commit_hash"])
    wt_path = resolve_path(cfg, "worktrees_dir") / exp_id
    repo_dir = wt_path if wt_path.is_dir() else resolve_path(cfg, "workspace_dir")
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=False,
        text=True,
        capture_output=True,
    )
    if proc.returncode == 0:
        return proc.stdout.strip()
    return "unknown"


def submit_benchmark(
    exp_id: str,
    hparams: dict[str, Any] | None = None,
    max_tier: int | None = None,
    candidate_path: str | None = None,
    workspace_root: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Check heartbeat and atomically queue an experiment benchmark job."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    hb_ok, hb_info = check_daemon_heartbeat(workspace_root=ws_root)
    if not hb_ok:
        return hb_info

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
    commit_hash = _resolve_commit_hash(exp_id, exp_record, cfg)

    if candidate_path is not None:
        resolved_candidate = candidate_path
    else:
        wt_cand = resolve_path(cfg, "worktrees_dir") / exp_id / "src" / "candidate.py"
        if wt_cand.is_file():
            resolved_candidate = str(wt_cand.resolve())
        elif exp_record.get("diff_path"):
            resolved_candidate = str(exp_record["diff_path"])
        else:
            resolved_candidate = str((resolve_path(cfg, "workspace_dir") / "src" / "candidate.py").resolve())

    pending_dir = resolve_path(cfg, "queue_pending_dir")
    pending_dir.mkdir(parents=True, exist_ok=True)
    job_path = pending_dir / f"{exp_id}.json"
    tmp_path = pending_dir / f".{exp_id}.json.tmp.{os.getpid()}"

    job_payload = {
        "exp_id": exp_id,
        "commit_hash": commit_hash,
        "candidate_path": resolved_candidate,
        "hparams": dict(hparams or {}),
        "submitted_at": utc_now_iso(),
        "max_tier": int(max_tier if max_tier is not None else cfg.get("default_max_tier", 3)),
    }
    tmp_path.write_text(json.dumps(job_payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, job_path)

    set_status(exp_id=exp_id, status="QUEUED", commit_hash=commit_hash, db_path=db_path)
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
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow queuing even if experiment status is not IMPL_READY",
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
        )
    except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1

    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
