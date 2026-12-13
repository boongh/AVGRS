"""Air-gapped host GPU benchmark daemon polling state/queue/pending/ sequentially."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

BENCH_DIR = Path(__file__).resolve().parent
DEFAULT_WORKSPACE_DIR = BENCH_DIR.parent / "avgrs_workspace"
CONTAINER_DATA_DIR = "/data"
REAL_DATA_SOURCES = {"tier1": "mnist", "tier2": "cifar10", "tier3": "cifar100"}
LOADER_VERSION = 2


class BenchmarkModeError(ValueError):
    """Invalid host benchmark mode or dataset directory."""


def _resolve_data_dir(
    workspace_dir: Path, data_dir: str | Path | None, synthetic: bool,
) -> Path | None:
    if synthetic:
        if data_dir is not None:
            raise BenchmarkModeError("Choose either --data-dir or --synthetic.")
        return None
    if data_dir is None or not str(data_dir).strip():
        raise BenchmarkModeError("Real benchmarks require --data-dir; use --synthetic for an infrastructure check.")
    try:
        path = Path(data_dir).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise BenchmarkModeError(f"Cannot resolve dataset directory: {data_dir}") from exc
    if not path.is_dir():
        raise BenchmarkModeError(f"Dataset path must be a directory: {path}")
    if path.is_relative_to(workspace_dir) or workspace_dir.is_relative_to(path):
        raise BenchmarkModeError("Dataset directory must be separate from the shared agent workspace.")
    return path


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
        "loader_version": LOADER_VERSION,
        "daemon_version": 2,
        "synthetic": cfg.get("_synthetic"),
    }
    tmp_path = hb_path.parent / f".daemon_heartbeat.tmp.{os.getpid()}"
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, hb_path)
    return hb_path


def _heartbeat_interval(cfg: dict[str, Any]) -> float:
    return max(0.01, min(10.0, float(cfg.get("heartbeat_ttl_sec", 120)) / 3))


def _pulse_heartbeat(workspace_dir: Path, cfg: dict[str, Any], stop: threading.Event) -> None:
    interval = _heartbeat_interval(cfg)
    while not stop.wait(interval):
        write_heartbeat(workspace_dir, cfg)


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


def _validate_provenance(telemetry: dict[str, Any], benchmark_mode: str) -> None:
    if telemetry.get("benchmark_mode") != benchmark_mode:
        raise ValueError(f"Benchmark telemetry did not report the requested mode: {benchmark_mode}")
    status = telemetry.get("status")
    if status not in ("COMPLETED", "BENCHMARKED", "ABORTED", "FAILED"):
        raise ValueError("Benchmark telemetry did not report a valid runner status")
    tiers = telemetry.get("tiers")
    if not isinstance(tiers, dict):
        raise ValueError("Benchmark telemetry must report a tiers object")  # noqa: TRY004 - invalid telemetry follows the ValueError recovery path
    tier_reached = telemetry.get("tier_reached")
    if (
        type(tier_reached) is not int
        or not 0 <= tier_reached <= len(REAL_DATA_SOURCES)
        or set(tiers) != {f"tier{tier_id}" for tier_id in range(1, tier_reached + 1)}
    ):
        raise ValueError("Benchmark telemetry tier_reached does not match the evaluated tiers")
    if status in ("COMPLETED", "BENCHMARKED") and not tiers:
        raise ValueError("Completed benchmark telemetry must report at least one scored tier")
    for tier_name, tier in tiers.items():
        if not isinstance(tier, dict):
            raise ValueError(f"Invalid benchmark telemetry tier: {tier_name}")  # noqa: TRY004 - invalid telemetry follows the ValueError recovery path
        data_source = "synthetic" if benchmark_mode == "synthetic" else REAL_DATA_SOURCES[tier_name]
        threshold = tier.get("pass_threshold")
        epochs = tier.get("epochs_per_task")
        if (
            tier.get("data_source") != data_source
            or type(threshold) not in (int, float)
            or not 0 <= threshold <= 1
            or type(epochs) is not int
            or epochs < 1
        ):
            raise ValueError(f"Benchmark telemetry has invalid data provenance or thresholds for {tier_name}")


def _validate_runtime(telemetry: dict[str, Any], job: dict[str, Any], snapshot: Path) -> None:
    """Check the runner's import report against the exact files staged by the host."""
    if telemetry["status"] == "FAILED" or (telemetry["status"] == "ABORTED" and not telemetry["tiers"]):
        return  # May have failed during import, with no learner or scores.
    report = telemetry.get("provenance")
    if not isinstance(report, dict) or report.get("loader_version") != LOADER_VERSION:
        raise ValueError("Missing or unsupported runtime loader provenance")
    hashes = report.get("source_hashes")
    module = report.get("learner_module")
    learner_file = report.get("learner_file")
    if (
        report.get("source_entry") != job["source_entry"]
        or not isinstance(module, str)
        or module.split(".")[0] != "src"
        or not isinstance(report.get("learner_qualname"), str)
        or not report["learner_qualname"]
        or not isinstance(learner_file, str)
        or not isinstance(hashes, dict)
    ):
        raise ValueError("Invalid runtime learner provenance")
    module_path = module.replace(".", "/")
    if learner_file not in (f"{module_path}.py", f"{module_path}/__init__.py"):
        raise ValueError("Runtime learner module does not match its file")
    expected = {f"src/{path.relative_to(snapshot).as_posix()}": path for path in snapshot.rglob("*.py")}
    required = {job["source_entry"], learner_file, "src/interface.py"}
    if "src/__init__.py" in expected:
        required.add("src/__init__.py")
    if job.get("rebenchmark_reason") == "loader_semantics_v1":
        # Every affected snapshot replaces the entry's class with one defined
        # in the initializer or imported from a sibling module.
        required.add("src/__init__.py")
        if learner_file == job["source_entry"]:
            raise ValueError("Recovery resolved the original learner instead of its package replacement")
    if not required.issubset(hashes):
        raise ValueError("Incomplete runtime source hashes")
    for name, digest in hashes.items():
        if name not in expected or hashlib.sha256(expected[name].read_bytes()).hexdigest() != digest:
            raise ValueError(f"Runtime hash mismatch for {name}")


def _update_state_db(
    db_path: Path,
    *,
    exp_id: str,
    status: str,
    tier_reached: int | None = None,
    primary_score: float | None = None,
    wall_clock_sec: float | None = None,
    peak_vram_mb: float | None = None,
    telemetry_path: str | None = None,
    claim_commit: str | None = None,
    claim_run: str | None = None,
) -> bool:
    if not db_path.is_file():
        return True
    updates: dict[str, Any] = {
        "status": status,
        "updated_at": _utc_now_iso(),
    }
    optional = {
        "tier_reached": tier_reached,
        "primary_score": primary_score,
        "wall_clock_sec": wall_clock_sec,
        "peak_vram_mb": peak_vram_mb,
        "telemetry_path": telemetry_path,
    }
    for col, val in optional.items():
        if val is not None:
            updates[col] = val
    if telemetry_path is not None:
        updates["primary_score"] = primary_score

    assignments = ", ".join(f"{col} = ?" for col in updates)
    params = [*updates.values(), exp_id]
    with closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn, conn:
        conn.execute("PRAGMA busy_timeout=5000;")
        where = "exp_id = ?"
        if claim_commit is not None:
            where += " AND status IN ('QUEUED', 'RUNNING') AND commit_hash = ?"
            params.append(claim_commit)
            # A replay reuses the same exp_id and commit. Its active synthesis
            # job distinguishes it from a stale copy of the original ticket.
            where += """ AND NOT EXISTS (
                SELECT 1 FROM synthesis_jobs WHERE exp_id = experiments.exp_id
                AND completed_at IS NULL AND run_id IS NOT ?
            )"""
            params.append(claim_run)
        updated = conn.execute(f"UPDATE experiments SET {assignments} WHERE {where}", params)
        return updated.rowcount == 1


def build_docker_command(
    *,
    exp_id: str,
    commit_hash: str,
    candidate_path: Path,
    artifact_dir: Path,
    hparams: dict[str, Any],
    max_tier: int,
    cfg: dict[str, Any],
    data_dir: Path | None,
    source_root: Path | None = None,
) -> list[str]:
    """Construct an air-gapped disposable GPU container invocation."""
    runtime = str(cfg.get("container_runtime", "docker"))
    gpu_image = str(cfg.get("gpu_image", "avgrs-gpu-bench:latest"))
    vram_cap = float(cfg.get("vram_cap_fraction", 0.25))
    min_steps = float(cfg.get("min_steps_per_sec", 1.0))

    bench_host = str(BENCH_DIR.resolve())
    cand_resolved = candidate_path.resolve()
    cand_dir = source_root.resolve() if source_root is not None else cand_resolved.parent
    container_candidate = cand_resolved.relative_to(cand_dir).as_posix()
    out_dir_host = str(artifact_dir.resolve())
    dataset_mount: list[str] = []
    dataset_args = ["--synthetic"]
    if data_dir is not None:
        mount = io.StringIO()
        csv.writer(mount).writerow(
            ("type=bind", f"source={data_dir}", f"target={CONTAINER_DATA_DIR}", "readonly"),
        )
        dataset_mount = ["--mount", mount.getvalue().removesuffix("\r\n")]
        dataset_args = ["--data-dir", CONTAINER_DATA_DIR]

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
        f"{cand_dir}:/candidate:ro",
        "-v",
        f"{out_dir_host}:/out:rw",
        *dataset_mount,
        gpu_image,
        *dataset_args,
        "--exp-id",
        exp_id,
        "--commit-hash",
        commit_hash,
        "--candidate",
        f"/candidate/{container_candidate}",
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


def _stage_source(job: dict[str, Any], repo: Path, snapshot: Path, artifact_dir: Path) -> Path:
    """Materialize regular files from the pinned Git tree without checkout filters."""
    if job.get("source_version") != 2:
        raise ValueError("Legacy benchmark ticket has no pinned source contract. Review and resubmit the experiment.")
    commit = job.get("commit_hash")
    if not isinstance(commit, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise ValueError("Benchmark ticket requires a full Git commit ID")
    entry = PurePosixPath(str(job.get("source_entry", "")))
    if (entry.parts[:1] != ("src",) or entry.suffix != ".py" or ".." in entry.parts
            or entry.as_posix() != job.get("source_entry")):
        raise ValueError("Benchmark entry must be a committed Python file under src/")
    if job.get("approval_mode") == "verifier":
        verdict = json.loads((artifact_dir / "verification.json").read_text(encoding="utf-8"))
        if (not isinstance(verdict, dict) or verdict.get("approved") is not True
                or any(verdict.get(k) != job.get(k) for k in ("exp_id", "commit_hash", "source_entry"))):
            raise ValueError("Verifier approval does not match the queued experiment, commit and entry")
    elif job.get("approval_mode") != "manual":
        raise ValueError("Benchmark ticket lacks an approval mode")

    def git(*args: str) -> bytes:
        # Address the inner object database explicitly across the dev-container/host boundary.
        cmd = ["git", "--no-replace-objects", "-c", "core.longpaths=true", "-c", f"safe.directory={repo.as_posix()}",
               f"--git-dir={repo / '.git'}", *args]
        result = subprocess.run(cmd, capture_output=True, check=False)
        if result.returncode:
            raise ValueError(f"Cannot read pinned Git source: {result.stderr.decode(errors='replace').strip()}")
        return result.stdout

    pinned = git("rev-parse", "--verify", f"refs/avgrs/benchmarks/{commit}^{{commit}}").decode().strip()
    if pinned != commit:
        raise ValueError("Benchmark source ref does not identify the queued commit")
    entries = git("ls-tree", "-rz", commit, "--", "src/")
    candidate = None
    for record in entries.split(b"\0"):
        if not record:
            continue
        metadata, name = record.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        path = PurePosixPath(name.decode("utf-8"))
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError(f"Unsupported source tree entry at {path}: expected a regular file")
        rel = path.relative_to("src")
        dest = snapshot.joinpath(*rel.parts)
        if (not dest.resolve().is_relative_to(snapshot) or ".." in rel.parts
                or (os.name == "nt" and any("\\" in part or ":" in part or part.endswith((".", " "))
                                            or Path(part).is_reserved() for part in rel.parts))):
            raise ValueError(f"Invalid source tree path: {path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as stream:
            stream.write(git("cat-file", "blob", oid.decode("ascii")))
        if mode == b"100755":
            dest.chmod(0o755)
        if path == entry:
            candidate = dest
    if candidate is None:
        raise ValueError(f"{entry} is missing from the pinned Git commit")
    return candidate


def process_ticket(
    ticket_path: Path,
    workspace_dir: Path,
    cfg: dict[str, Any],
    *,
    data_dir: Path | None,
) -> dict[str, Any]:
    """Execute one queued benchmark job sequentially inside a disposable GPU container."""
    job = json.loads(ticket_path.read_text(encoding="utf-8"))
    recovery = bool(job.get("rebenchmark_reason"))
    if recovery and data_dir is None:
        raise BenchmarkModeError("Historical recovery requires a real dataset")
    exp_id = str(job["exp_id"])
    if exp_id != ticket_path.stem:
        raise ValueError(f"Ticket does not match its experiment ID: {ticket_path.name}")
    commit_hash = str(job.get("commit_hash", "unknown"))
    hparams = job.get("hparams") if isinstance(job.get("hparams"), dict) else {}
    max_tier = int(job.get("max_tier", cfg.get("default_max_tier", 3)))

    db_path = _resolve_ws_path(workspace_dir, cfg, "db_path", "state/state.db")
    exp_art_root = _resolve_ws_path(
        workspace_dir, cfg, "experiments_artifacts_dir", "state/artifacts/experiments"
    )
    done_dir = _resolve_ws_path(workspace_dir, cfg, "queue_done_dir", "state/queue/done")
    done_dir.mkdir(parents=True, exist_ok=True)
    done_path = done_dir / ticket_path.name

    if not _update_state_db(db_path, exp_id=exp_id, status="RUNNING", claim_commit=commit_hash,
                            claim_run=job.get("run_id")):
        # Never overwrite a newer run's DB row, telemetry or archived ticket.
        if ticket_path.is_file() and json.loads(ticket_path.read_text(encoding="utf-8")) == job:
            os.replace(ticket_path, done_dir / f"{exp_id}.{time.time_ns()}.stale")
        return {"experiment_id": exp_id, "status": "SKIPPED", "reason": "Ticket is no longer current"}

    artifact_dir = exp_art_root / exp_id
    artifact_dir.mkdir(parents=True, exist_ok=True)
    telemetry_path = artifact_dir / "telemetry.json"
    telemetry_path.unlink(missing_ok=True)

    total_timeout = _compute_total_timeout(cfg, max_tier)
    t0 = time.monotonic()
    status = "FAILED"
    abort_reason = ""
    benchmark_mode = "synthetic" if data_dir is None else "real"
    telemetry: dict[str, Any] | None = None
    try:
        if job.get("source_version") == 2 and not db_path.is_file():
            raise ValueError("Queued source has no registered experiment database")
        stop = threading.Event()
        pulse = threading.Thread(target=_pulse_heartbeat, args=(workspace_dir, cfg, stop), daemon=True)
        write_heartbeat(workspace_dir, cfg)
        pulse.start()
        try:
            repo = _resolve_ws_path(workspace_dir, cfg, "workspace_dir", "workspace")
            with tempfile.TemporaryDirectory(prefix="avgrs-benchmark-") as tmp:
                snapshot = Path(tmp).resolve() / "source"
                snapshot.mkdir()
                candidate = _stage_source(job, repo, snapshot, artifact_dir)
                # The replay container should have no write access to the
                # original result, writeup, verification or recovery marker.
                output_dir = snapshot.parent / "output" if recovery else artifact_dir
                output_dir.mkdir(exist_ok=True)
                cmd = build_docker_command(
                    exp_id=exp_id, commit_hash=commit_hash, candidate_path=candidate, source_root=snapshot,
                    artifact_dir=output_dir, hparams=hparams, max_tier=max_tier, cfg=cfg, data_dir=data_dir,
                )
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=total_timeout, check=False)
                output = output_dir / "telemetry.json"
                if output.is_file():
                    telemetry = json.loads(output.read_text(encoding="utf-8"))
                    if not isinstance(telemetry, dict):
                        raise ValueError("telemetry.json must contain a JSON object")
                    if telemetry.get("experiment_id") != exp_id or telemetry.get("commit_hash") != commit_hash:
                        raise ValueError("Benchmark telemetry identity does not match the queued experiment and commit")
                    _validate_provenance(telemetry, benchmark_mode)
                    _validate_runtime(telemetry, job, snapshot)
                else:
                    abort_reason = f"Container exited rc={proc.returncode}: {(proc.stderr or 'No telemetry.json produced')[:300]}"
        finally:
            stop.set()
            pulse.join()
    except subprocess.TimeoutExpired:
        status = "ABORTED"
        abort_reason = f"BENCHMARK_TIMEOUT: container exceeded {total_timeout:.1f}s"
    except (OSError, ValueError, sqlite3.Error) as exc:
        telemetry = None
        abort_reason = str(exc)

    if telemetry is None:
        telemetry = {
            "experiment_id": exp_id,
            "commit_hash": commit_hash,
            "benchmark_mode": benchmark_mode,
            "status": status,
            "abort_reason": abort_reason,
            "tier_reached": 0,
            "primary_score": None,
            "composite_score": None,
            "wall_clock_sec": round(time.monotonic() - t0, 4),
            "peak_vram_mb": 0.0,
            "tiers": {},
        }
    telemetry["approval_mode"] = job.get("approval_mode")
    if "run_id" in job:
        telemetry["run_id"] = job["run_id"]
    if recovery:
        telemetry["rebenchmark_reason"] = job["rebenchmark_reason"]
        telemetry["original_run_id"] = job.get("original_run_id")
    temp_telemetry = telemetry_path.with_name(f".telemetry.tmp.{os.getpid()}")
    try:
        temp_telemetry.write_text(json.dumps(telemetry, indent=2), encoding="utf-8")
        os.replace(temp_telemetry, telemetry_path)
    finally:
        temp_telemetry.unlink(missing_ok=True)

    status = str(telemetry["status"])
    if status == "BENCHMARKED":
        status = "COMPLETED"

    if benchmark_mode == "synthetic":
        status = "FAILED" if status == "FAILED" else "SYNTHETIC"
        primary_score = None
        tier_reached = 0
    else:
        primary_score = None if status == "FAILED" or (recovery and status != "COMPLETED") else _extract_primary_score(telemetry)
        tier_reached = int(telemetry["tier_reached"])
    wall_clock = telemetry.get("wall_clock_sec")
    peak_vram = telemetry.get("peak_vram_mb")

    telemetry_ref = telemetry_path.resolve()
    if telemetry_ref.is_relative_to(workspace_dir):
        telemetry_ref = telemetry_ref.relative_to(workspace_dir)
    _update_state_db(
        db_path,
        exp_id=exp_id,
        status=status,
        tier_reached=tier_reached,
        primary_score=primary_score,
        wall_clock_sec=float(wall_clock) if isinstance(wall_clock, (int, float)) else None,
        peak_vram_mb=float(peak_vram) if isinstance(peak_vram, (int, float)) else None,
        telemetry_path=telemetry_ref.as_posix(),
    )

    os.replace(ticket_path, done_path)
    write_heartbeat(workspace_dir, cfg)
    return telemetry


@contextmanager
def _dispatch_lock(pending_dir: Path):
    """Only one daemon may dispatch at once. Closing the file releases the OS lock on crash."""
    with (pending_dir / ".daemon.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
        else:
            yield True


def _ordered_tickets(pending_dir: Path, synthetic: bool) -> list[Path]:
    # Keep migration tickets invisible to pre-v2 daemons and to synthetic runs.
    recovery_dir = pending_dir.parent / "recovery"
    directories = [pending_dir] if synthetic else [pending_dir, recovery_dir]
    tickets = []
    for directory in directories:
        for path in directory.glob("*.json"):
            try:
                ticket = json.loads(path.read_text(encoding="utf-8"))
                mtime = path.stat().st_mtime_ns
            except FileNotFoundError:
                continue  # A submitter rolled back publication.
            if synthetic and ticket.get("rebenchmark_reason"):
                continue
            low = directory == recovery_dir or ticket.get("benchmark_priority") == "low"
            tickets.append((low, ticket.get("submitted_at") or "", mtime, path))
    return [item[-1] for item in sorted(tickets)]


def run_once(
    workspace_dir: str | Path | None = None,
    max_jobs: int | None = None,
    *,
    data_dir: str | Path | None = None,
    synthetic: bool = False,
) -> list[dict[str, Any]]:
    """Refresh heartbeat and sequentially drain up to max_jobs pending tickets."""
    ws = Path(workspace_dir).resolve() if workspace_dir is not None else DEFAULT_WORKSPACE_DIR
    resolved_data_dir = _resolve_data_dir(ws, data_dir, synthetic)
    cfg = _load_workspace_config(ws)
    cfg["_synthetic"] = synthetic

    pending_dir = _resolve_ws_path(ws, cfg, "queue_pending_dir", "state/queue/pending")
    pending_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    with _dispatch_lock(pending_dir) as acquired:
        if not acquired:
            return results
        write_heartbeat(ws, cfg)
        tickets = _ordered_tickets(pending_dir, synthetic)
        limit = len(tickets) if max_jobs is None else min(len(tickets), int(max_jobs))
        for index in range(limit):
            # New submissions during a multi-minute run outrank the entire backlog.
            if index:
                tickets = _ordered_tickets(pending_dir, synthetic)
            if not tickets:
                break
            results.append(process_ticket(tickets[0], ws, cfg, data_dir=resolved_data_dir))
    return results


def run_daemon(
    workspace_dir: str | Path | None = None,
    poll_interval_sec: float = 2.0,
    once: bool = False,
    max_jobs: int | None = None,
    *,
    data_dir: str | Path | None = None,
    synthetic: bool = False,
) -> list[dict[str, Any]]:
    """Run the host GPU benchmark daemon loop (or single pass when once=True)."""
    if once:
        return run_once(workspace_dir, max_jobs, data_dir=data_dir, synthetic=synthetic)

    processed: list[dict[str, Any]] = []
    while True:
        remaining = None if max_jobs is None else max_jobs - len(processed)
        batch = run_once(workspace_dir, remaining, data_dir=data_dir, synthetic=synthetic)
        if max_jobs is not None:
            processed.extend(batch)
            if len(processed) >= max_jobs:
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
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--data-dir", help="Host-only directory containing local torchvision datasets")
    mode.add_argument("--synthetic", action="store_true", help="Run infrastructure checks with generated samples")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        results = run_daemon(
            workspace_dir=args.workspace,
            poll_interval_sec=args.poll_interval,
            once=args.once,
            max_jobs=args.max_jobs,
            data_dir=args.data_dir,
            synthetic=args.synthetic,
        )
    except BenchmarkModeError as exc:
        parser.error(str(exc))
    print(json.dumps({"processed": len(results), "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
