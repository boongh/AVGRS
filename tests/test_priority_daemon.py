"""Daemon recovery tests without a GPU, Docker, or access to live state."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from avgrs_workspace.tools import db_cli
from hidden_benchmark import daemon
from tests.benchmark_payload import runtime_provenance


def publish(directory, exp, submitted, low=False):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{exp}.json"
    job = {
        "exp_id": exp, "submitted_at": submitted, "commit_hash": "a" * 40,
        "source_entry": "src/candidate.py", "run_id": "new", "source_version": 2,
    }
    if low:
        job.update(benchmark_priority="low", rebenchmark_reason="loader_semantics_v1", original_run_id="old")
    path.write_text(json.dumps(job))
    return path


def test_dispatch_rescans_after_each_job(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    data = tmp_path / "data"
    data.mkdir()
    pending = ws / "state/queue/pending"
    recovery = pending.parent / "recovery"
    publish(recovery, "exp_001", "2026-12-01T01:00:00Z", low=True)
    publish(pending, "exp_002", "2026-12-01T00:00:00Z", low=True)
    publish(pending, "exp_003", "2026-12-02T01:00:00Z")
    publish(pending, "exp_004", "2026-12-02T00:00:00Z")

    def process(path, *args, **kwargs):
        if path.stem == "exp_002":
            publish(pending, "exp_005", "2026-12-03T00:00:00Z")
            # A second process cannot claim the in-progress job.
            assert daemon.run_once(ws, data_dir=data) == []
        path.unlink()
        return path.stem

    monkeypatch.setattr(daemon, "process_ticket", process)
    assert daemon.run_once(ws, data_dir=data) == ["exp_004", "exp_003", "exp_002", "exp_005"]
    assert daemon.run_once(ws, synthetic=True) == []
    assert daemon.run_once(ws, data_dir=data) == ["exp_001"]
    heartbeat = json.loads((pending.parent / ".daemon_heartbeat").read_text())
    assert heartbeat["daemon_version"] == 2 and heartbeat["synthetic"] is False


@pytest.mark.parametrize("problem", [None, "hash", "loader", "init", "original", "stale"])
def test_recovery_only_publishes_verified_scores(tmp_path, monkeypatch, problem):
    ws = tmp_path / "workspace"
    data = tmp_path / "data"
    data.mkdir()
    state = ws / "state"
    queue = state / "queue"
    artifacts = state / "artifacts/experiments/exp_1"
    artifacts.mkdir(parents=True)
    archive = artifacts / "runs/old"
    archive.mkdir(parents=True)
    (archive / "telemetry.json").write_text("historical")
    recovery = publish(queue / "recovery", "exp_1", "2026-12-01T00:00:00Z", low=True)
    with closing(sqlite3.connect(state / "state.db")) as db, db:
        db.executescript(db_cli.SCHEMA_SQL)
        db.execute("""INSERT INTO experiments
            (exp_id, title, hypothesis, status, commit_hash, created_at, updated_at)
            VALUES ('exp_1', 'Replay', 'Test', 'QUEUED', ?, 'now', 'now')""", ("a" * 40,))
        db.execute("""INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at)
            VALUES ('new', 'exp_1', ?, 1, 1)""", ("a" * 40,))

    def stage(job, repo, snapshot, artifact_dir):
        for name in ("__init__", "candidate", "interface"):
            (snapshot / f"{name}.py").touch()
        return snapshot / "candidate.py"

    def run(cmd, **kwargs):
        output = Path(next(arg for arg in cmd if arg.endswith(":/out:rw")).removesuffix(":/out:rw"))
        assert output != artifacts
        report = runtime_provenance(cmd)
        if problem != "original":
            report.update(learner_module="src", learner_file="src/__init__.py")
        if problem == "hash":
            report["source_hashes"]["src/candidate.py"] = "f" * 64
        if problem == "init":
            del report["source_hashes"]["src/__init__.py"]
        if problem == "loader":
            report["loader_version"] = 1
        payload = {
            "experiment_id": "exp_1", "commit_hash": "a" * 40, "benchmark_mode": "real",
            "status": "COMPLETED", "tier_reached": 1, "primary_score": 0.7, "provenance": report,
            "tiers": {"tier1": {"data_source": "mnist", "pass_threshold": 0.55, "epochs_per_task": 2}},
        }
        (output / "telemetry.json").write_text(json.dumps(payload))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(daemon, "_stage_source", stage)
    monkeypatch.setattr(daemon.subprocess, "run", run)
    if problem == "stale":
        stale = publish(queue / "pending", "exp_1", "2026-12-03T00:00:00Z")
        stale.write_text(json.dumps({**json.loads(stale.read_text()), "run_id": "old"}))
        assert daemon.run_once(ws, data_dir=data, max_jobs=1)[0]["status"] == "SKIPPED"
        assert recovery.exists() and not (artifacts / "telemetry.json").exists()

    [result] = daemon.run_once(ws, data_dir=data)
    assert result["run_id"] == "new" and result["original_run_id"] == "old"
    assert (archive / "telemetry.json").read_text() == "historical"
    assert json.loads((queue / "done/exp_1.json").read_text())["run_id"] == "new"
    assert not recovery.exists()
    with closing(sqlite3.connect(state / "state.db")) as db:
        status, score = db.execute("SELECT status, primary_score FROM experiments").fetchone()
    if problem in (None, "stale"):
        assert (status, score) == ("COMPLETED", 0.7)
    else:
        assert (status, score) == ("FAILED", None)
