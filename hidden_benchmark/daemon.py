"""Air-gapped host GPU benchmark daemon polling state/queue/pending/ sequentially."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

BENCH_DIR = Path(__file__).resolve().parent
DEFAULT_WORKSPACE_DIR = BENCH_DIR.parent / "avgrs_workspace"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_workspace_config(workspace_dir: Path) -> dict[str, Any]:
    cfg_path = workspace_dir / "tools" / "config.yaml"
    if cfg_path.is_file():
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def _resolve_ws_path(workspace_dir: Path, cfg: dict[str, Any], key: str, default_rel: str) -> Path:
    raw = str(cfg.get(key, default_rel))
    p = Path(raw)
    return p if p.is_absolute() else (workspace_dir / p).resolve()


def write_heartbeat(workspace_dir: Path, cfg: dict[str, Any] | None = None) -> Path:
    """Atomically write state/queue/.daemon_heartbeat with current UTC timestamp."""
    cfg = cfg if cfg is not None else _load_workspace_config(workspace_dir)
    hb_path = _resolve_ws_path(workspace_dir, cfg, "heartbeat_path", "state/queue/.daemon_heartbeat")
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": _utc_now_iso(),
        "epoch": time.time(),
        "pid": os.getpid(),
    }
    tmp_path = hb_path.parent / f".daemon_heartbeat.tmp.{os.getpid()}"
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, hb_path)
    return hb_path


def _extract_primary_score(telemetry: dict[str, Any]) -> float | None:
    top_score = telemetry.get("primary_score")
    if isinstance(top_score, (int, float)):
        return float(top_score)
    tiers = telemetry.get("tiers")
    if isinstance(tiers, dict) and tiers:
        def _tier_sort_key(item: tuple[str, Any]) -> tuple[int, str]:
            name = item[0]
            digits = "".join(ch for ch in name if ch.isdigit())
            return (int(digits) if digits else 0, name)

        for _tname, tdata in sorted(tiers.items(), key=_tier_sort_key, reverse=True):
            if isinstance(tdata, dict):
                ps = tdata.get("primary_score")
                if isinstance(ps, (int, float)):
                    return float(ps)
    return None


def _update_state_db(
    db_path: Path,
    *,
    exp_id: str,
    status: str,
    tier_reached: int | None = None,
    primary_score: float | None = None,
    wall_clock_sec: float | None = None,
    peak_vram_mb: float | None = None,
    commit_hash: str | None = None,
    telemetry_path: str | None = None,
) -> None:
    if not db_path.is_file():
        return
    updates: dict[str, Any] = {
        "status": status,
        "updated_at": _utc_now_iso(),
    }
    optional = {
        "tier_reached": tier_reached,
        "primary_score": primary_score,
        "wall_clock_sec": wall_clock_sec,
        "peak_vram_mb": peak_vram_mb,
        "commit_hash": commit_hash,
        "telemetry_path": telemetry_path,
    }
    for col, val in optional.items():
        if val is not None:
            updates[col] = val

    assignments = ", ".join(f"{col} = ?" for col in updates)
    params = [*updates.values(), exp_id]
    with sqlite3.connect(str(db_path), timeout=10.0) as conn:
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(f"UPDATE experiments SET {assignments} WHERE exp_id = ?", params)
        conn.commit()


def build_docker_command(
    *,
    exp_id: str,
    commit_hash: str,
    candidate_path: Path,
    artifact_dir: Path,
    hparams: dict[str, Any],
    max_tier: int,
    cfg: dict[str, Any],
) -> list[str]:
    """Construct an air-gapped disposable GPU container invocation."""
    runtime = str(cfg.get("container_runtime", "docker"))
    gpu_image = str(cfg.get("gpu_image", "avgrs-gpu-bench:latest"))
    vram_cap = float(cfg.get("vram_cap_fraction", 0.80))
    min_steps = float(cfg.get("min_steps_per_sec", 1.0))

    bench_host = str(BENCH_DIR.resolve())
    cand_resolved = candidate_path.resolve()
    cand_dir_host = str(cand_resolved.parent)
    out_dir_host = str(artifact_dir.resolve())

    return [
        runtime,
        "run",
        "--rm",
        "--gpus",
        "all",
        "--network=none",
        "--read-only",
        "--tmpfs",
        "/tmp:size=2g",
        "-v",
        f"{bench_host}:/bench:ro",
        "-v",
        f"{cand_dir_host}:/candidate:ro",
        "-v",
        f"{out_dir_host}:/out:rw",
        gpu_image,
        "--exp-id",
        exp_id,
        "--commit-hash",
        commit_hash,
        "--candidate",
        f"/candidate/{cand_resolved.name}",
        "--output",
        "/out/telemetry.json",
        "--hparams",
        json.dumps(hparams),
        "--max-tier",
        str(max_tier),
        "--vram-cap",
        str(vram_cap),
        "--min-steps-per-sec",
        str(min_steps),
    ]


def _compute_total_timeout(cfg: dict[str, Any], max_tier: int) -> float:
    timeouts = cfg.get("tier_timeout_sec", {1: 120, 2: 300, 3: 600})
    total = 0.0
    if isinstance(timeouts, dict):
        for tid in range(1, max_tier + 1):
            val = timeouts.get(tid, timeouts.get(str(tid), 180))
            total += float(val)
    return max(60.0, total + 30.0)


def process_ticket(
    ticket_path: Path,
    workspace_dir: Path,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Execute one queued benchmark job sequentially inside a disposable GPU container."""
    job = json.loads(ticket_path.read_text(encoding="utf-8"))
    exp_id = str(job["exp_id"])
    commit_hash = str(job.get("commit_hash", "unknown"))
    candidate_raw = Path(str(job["candidate_path"]))
    candidate_path = (
        candidate_raw if candidate_raw.is_absolute() else (workspace_dir / candidate_raw)
    )
    hparams = job.get("hparams") if isinstance(job.get("hparams"), dict) else {}
    max_tier = int(job.get("max_tier", cfg.get("default_max_tier", 3)))

    db_path = _resolve_ws_path(workspace_dir, cfg, "db_path", "state/state.db")
    exp_art_root = _resolve_ws_path(
        workspace_dir, cfg, "experiments_artifacts_dir", "state/artifacts/experiments"
    )
    done_dir = _resolve_ws_path(workspace_dir, cfg, "queue_done_dir", "state/queue/done")
    done_dir.mkdir(parents=True, exist_ok=True)

    artifact_dir = exp_art_root / exp_id
    artifact_dir.mkdir(parents=True, exist_ok=True)
    telemetry_path = artifact_dir / "telemetry.json"

    _update_state_db(db_path, exp_id=exp_id, status="RUNNING", commit_hash=commit_hash)

    cmd = build_docker_command(
        exp_id=exp_id,
        commit_hash=commit_hash,
        candidate_path=candidate_path,
        artifact_dir=artifact_dir,
        hparams=hparams,
        max_tier=max_tier,
        cfg=cfg,
    )
    total_timeout = _compute_total_timeout(cfg, max_tier)

    t0 = time.monotonic()
    timed_out = False
    proc: subprocess.CompletedProcess[str] | None = None
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=total_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        timed_out = True

    if timed_out and not telemetry_path.is_file():
        fallback = {
            "experiment_id": exp_id,
            "commit_hash": commit_hash,
            "status": "ABORTED",
            "abort_reason": f"BENCHMARK_TIMEOUT: container exceeded {total_timeout:.1f}s",
            "tier_reached": 0,
            "primary_score": None,
            "wall_clock_sec": round(time.monotonic() - t0, 4),
            "peak_vram_mb": 0.0,
            "tiers": {},
        }
        telemetry_path.write_text(json.dumps(fallback, indent=2), encoding="utf-8")

    if telemetry_path.is_file():
        telemetry = json.loads(telemetry_path.read_text(encoding="utf-8"))
    else:
        err_msg = (proc.stderr if proc is not None else "") or "No telemetry.json produced"
        telemetry = {
            "experiment_id": exp_id,
            "commit_hash": commit_hash,
            "status": "FAILED",
            "abort_reason": f"Container exited rc={proc.returncode if proc else -1}: {err_msg[:300]}",
            "tier_reached": 0,
            "primary_score": None,
            "wall_clock_sec": round(time.monotonic() - t0, 4),
            "peak_vram_mb": 0.0,
            "tiers": {},
        }
        telemetry_path.write_text(json.dumps(telemetry, indent=2), encoding="utf-8")

    status = str(telemetry.get("status", "FAILED"))
    if status not in {"COMPLETED", "ABORTED", "FAILED"}:
        status = "COMPLETED" if status == "BENCHMARKED" else "FAILED"

    primary_score = _extract_primary_score(telemetry)
    tier_reached = int(telemetry.get("tier_reached", 0))
    wall_clock = telemetry.get("wall_clock_sec")
    peak_vram = telemetry.get("peak_vram_mb")

    _update_state_db(
        db_path,
        exp_id=exp_id,
        status=status,
        tier_reached=tier_reached,
        primary_score=primary_score,
        wall_clock_sec=float(wall_clock) if isinstance(wall_clock, (int, float)) else None,
        peak_vram_mb=float(peak_vram) if isinstance(peak_vram, (int, float)) else None,
        commit_hash=commit_hash,
        telemetry_path=str(telemetry_path.resolve()),
    )

    done_path = done_dir / ticket_path.name
    os.replace(ticket_path, done_path)
    write_heartbeat(workspace_dir, cfg)
    return telemetry


def run_once(
    workspace_dir: str | Path | None = None,
    max_jobs: int | None = None,
) -> list[dict[str, Any]]:
    """Refresh heartbeat and sequentially drain up to max_jobs pending tickets."""
    ws = Path(workspace_dir).resolve() if workspace_dir is not None else DEFAULT_WORKSPACE_DIR
    cfg = _load_workspace_config(ws)
    write_heartbeat(ws, cfg)

    pending_dir = _resolve_ws_path(ws, cfg, "queue_pending_dir", "state/queue/pending")
    pending_dir.mkdir(parents=True, exist_ok=True)
    tickets = sorted(pending_dir.glob("*.json"))
    if max_jobs is not None:
        tickets = tickets[: max(0, int(max_jobs))]

    results: list[dict[str, Any]] = []
    for ticket_path in tickets:
        results.append(process_ticket(ticket_path, ws, cfg))
    return results


def run_daemon(
    workspace_dir: str | Path | None = None,
    poll_interval_sec: float = 2.0,
    once: bool = False,
    max_jobs: int | None = None,
) -> list[dict[str, Any]]:
    """Run the host GPU benchmark daemon loop (or single pass when once=True)."""
    if once:
        return run_once(workspace_dir=workspace_dir, max_jobs=max_jobs)

    processed: list[dict[str, Any]] = []
    while True:
        batch = run_once(workspace_dir=workspace_dir, max_jobs=max_jobs)
        processed.extend(batch)
        if max_jobs is not None and len(processed) >= max_jobs:
            break
        time.sleep(max(0.1, poll_interval_sec))
    return processed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AVGRS air-gapped host GPU benchmark daemon")
    parser.add_argument(
        "--workspace",
        default=str(DEFAULT_WORKSPACE_DIR),
        help="Path to avgrs_workspace directory",
    )
    parser.add_argument("--once", action="store_true", help="Process pending queue once and exit")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--max-jobs", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    results = run_daemon(
        workspace_dir=args.workspace,
        poll_interval_sec=args.poll_interval,
        once=bool(args.once),
        max_jobs=args.max_jobs,
    )
    print(json.dumps({"processed": len(results), "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
