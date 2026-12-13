"""Replay migrations use isolated Git and SQLite fixtures."""

import sqlite3
import subprocess
from contextlib import closing

import pytest

from avgrs_workspace.tools import db_cli
from hidden_benchmark import recover_loader as migration


def test_only_registration_is_affected():
    assert not migration.replaces_learner(b'"""docstring"""')
    assert not migration.replaces_learner(b"from src.candidate import CandidateLearner")
    assert migration.replaces_learner(b"candidate.CandidateLearner = RetrievalLearner")


def test_replay_after_interrupted_publication(tmp_path, monkeypatch):
    repo = tmp_path / "workspace"
    (repo / "src").mkdir(parents=True)
    (repo / "src/__init__.py").write_text("candidate.CandidateLearner = Replacement")
    (repo / "src/candidate.py").write_text("class CandidateLearner: pass")

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    git("init", "-q")
    git("add", "src")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.test",
        "commit",
        "-qm",
        "test",
    )
    commit = git("rev-parse", "HEAD")
    git("update-ref", f"refs/avgrs/benchmarks/{commit}", commit)
    exp = "exp_0116"
    original = "a" * 32
    db_cli.init_db(workspace_root=tmp_path)
    db_cli.propose_experiment("test", "test", exp_id=exp, workspace_root=tmp_path)
    state = tmp_path / "state"
    directory = state / "artifacts/experiments" / exp
    job = {
        "exp_id": exp,
        "commit_hash": commit,
        "source_entry": "src/candidate.py",
        "approval_mode": "verifier",
        "run_id": original,
        "source_version": 2,
        "hparams": {"lr": 0.25},
        "max_tier": 2,
    }
    publish = migration.publish
    publish(state / "queue/done/exp_0116.json", job)
    publish(directory / "verification.json", dict(job, approved=True))
    publish(directory / "writeup.md", b"unreliable")
    publish(
        directory / "telemetry.json",
        {
            "experiment_id": exp,
            "commit_hash": commit,
            "run_id": original,
            "status": "COMPLETED",
            "benchmark_mode": "real",
        },
    )
    with closing(sqlite3.connect(state / "state.db")) as conn:
        conn.execute(
            "UPDATE experiments SET status='COMPLETED',primary_score=0.5,commit_hash=?",
            (commit,),
        )
        conn.commit()
        assert migration.recover(tmp_path)["affected"] == 1
        assert conn.execute("SELECT primary_score FROM experiments").fetchone() == (
            0.5,
        )
        target = state / "queue/recovery/exp_0116.json"

        def interrupt(path, payload):
            if path == target:
                raise OSError("interrupted")
            publish(path, payload)

        monkeypatch.setattr(migration, "publish", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            migration.recover(tmp_path, True)
        assert conn.execute(
            "SELECT status,primary_score FROM experiments"
        ).fetchone() == ("QUEUED", None)
        monkeypatch.setattr(migration, "publish", publish)
        assert migration.recover(tmp_path, True)["published"] == 1
        assert migration.recover(tmp_path, True)["published"] == 0
        replay = migration.read(target)
        assert replay["run_id"] != original and replay["hparams"] == job["hparams"]
        assert replay["benchmark_priority"] == "low"
        assert conn.execute("SELECT run_id FROM synthesis_jobs").fetchall() == [
            (replay["run_id"],)
        ]
        archive = directory / "runs" / original / migration.REASON
        assert migration.read(archive / "ticket.json") == job
        assert (archive / "writeup.md").read_bytes() == b"unreliable"
        assert not (directory / "telemetry.json").exists()
