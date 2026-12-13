"""Exercise synthesis claims and persistence against an isolated SQLite database."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from avgrs_workspace.tools import _common, db_cli, synthesis_queue


@pytest.fixture
def queue(tmp_path):
    queue = synthesis_queue.SynthesisQueue(_common.load_config(tmp_path))
    db_cli.init_db(db_path=queue.db)
    return queue


def experiment(queue, exp_id, *, status="QUEUED", job=True, approval_mode="verifier"):
    commit = "a" * 40
    artifact = queue.artifacts / exp_id
    artifact.mkdir(parents=True)
    telemetry = artifact / "telemetry.json"
    telemetry.write_text(json.dumps({
        "experiment_id": exp_id, "commit_hash": commit, "approval_mode": approval_mode,
        "benchmark_mode": "real", "status": status,
    }), encoding="utf-8")
    with closing(db_cli.get_connection(db_path=queue.db)) as conn, conn:
        conn.execute("""
            INSERT INTO experiments (exp_id, title, hypothesis, status, commit_hash, telemetry_path, created_at, updated_at)
            VALUES (?, ?, 'test', ?, ?, ?, 'now', 'now')
        """, (exp_id, exp_id, status, commit, telemetry.relative_to(queue.workspace).as_posix()))
        if job:
            conn.execute("""
                INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at)
                VALUES (?, ?, ?, 1, 1)
            """, (exp_id, exp_id, commit))
    return artifact


def test_recovery_revokes_old_synthesis_and_allows_only_corrected_run(queue):
    artifact = experiment(queue, "old", status="COMPLETED")
    job = queue.claim("old")["job"]
    (artifact / "loader_recovery.json").write_text(json.dumps({"original_run_id": "old", "run_id": "new"}))
    assert not queue.update("old", job["token"], "save", None)["owned"]
    with closing(db_cli.get_connection(db_path=queue.db)) as conn, conn:
        conn.execute("UPDATE synthesis_jobs SET completed_at = 1 WHERE run_id = 'old'")
        conn.execute("""INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at)
                        SELECT 'new', exp_id, commit_hash, 2, 2 FROM experiments WHERE exp_id='old'""")
    assert queue.ready() == []
    assert queue.claim("old").get("pending")
    path = artifact / "telemetry.json"
    data = json.loads(path.read_text())
    data.update(run_id="new", provenance={"loader_version": 2})
    path.write_text(json.dumps(data))
    assert queue.ready() == ["old"]
    assert queue.claim("old")["job"]["run_id"] == "new"


def test_claim_only_after_gpu_terminal_and_expired_owner_cannot_write(queue):
    experiment(queue, "exp_1")
    assert queue.ready() == []
    assert queue.claim("exp_1") == {"tracked": True, "pending": True}
    with closing(db_cli.get_connection(db_path=queue.db)) as conn, conn:
        conn.execute("UPDATE experiments SET status = 'COMPLETED' WHERE exp_id = 'exp_1'")
    assert queue.ready() == ["exp_1"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(queue.claim, ["exp_1", "exp_1"]))
    owned, = [claim["job"] for claim in claims if "job" in claim]
    with closing(db_cli.get_connection(db_path=queue.db)) as conn, conn:
        conn.execute("UPDATE synthesis_jobs SET lease_until = ? WHERE run_id = 'exp_1'", (time.time() - 1,))
    replacement = queue.claim("exp_1")["job"]
    assert queue.update("exp_1", owned["token"], "save", None) == {"owned": False}
    assert queue.update("exp_1", owned["token"], "release", None) == {"owned": False}
    assert queue.update("exp_1", replacement["token"], "renew", None) == {"owned": True}


def test_batch_scoped_claim_leaves_another_batchs_job_available(queue):
    experiment(queue, "exp_1", status="COMPLETED")
    with closing(db_cli.get_connection(db_path=queue.db)) as conn, conn:
        conn.execute("INSERT INTO synthesis_batch_origins VALUES (?, ?)", ("exp_1", "original-batch"))

    assert queue.claim("exp_1", batch_id="another-batch") == {"tracked": True, "pending": True}
    assert queue.claim("exp_1", batch_id="original-batch")["job"]["batch_id"] == "original-batch"


def test_saved_result_and_literature_survive_cleanup_failure_without_duplicate_writes(queue, monkeypatch):
    artifact = experiment(queue, "exp_1", status="COMPLETED")
    job = queue.claim("exp_1")["job"]
    result = {"writeup_markdown": "# Findings", "literature": [{
        "title": "Novel result", "category": "RELATED_PRIOR_ART", "summary": "Example result",
    }]}
    keys = (job["run_id"], job["token"])
    invalid = {**result, "literature": [*result["literature"], {"category": "INVALID", "title": "x", "summary": "x"}]}
    with pytest.raises(ValueError, match="Invalid category"):
        queue.update(*keys, "save", invalid)
    with closing(db_cli.get_connection(db_path=queue.db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM literature").fetchone()[0] == 0
    assert queue.update(*keys, "save", result) == {"owned": True}

    def fail_cleanup(*args, **kwargs):
        raise OSError("Temporary filesystem failure")

    with monkeypatch.context() as patch:
        patch.setattr(synthesis_queue, "cleanup_worktree", fail_cleanup)
        with pytest.raises(OSError, match="Temporary filesystem failure"):
            queue.update(*keys, "finish", None)
    queue.update(*keys, "release", "Temporary filesystem failure")
    assert queue.ready() == []
    with closing(db_cli.get_connection(db_path=queue.db)) as conn, conn:
        conn.execute("UPDATE synthesis_jobs SET available_at = 0 WHERE run_id = 'exp_1'")
    job = queue.claim("exp_1")["job"]
    assert job["saved"]
    monkeypatch.setattr(synthesis_queue, "cleanup_worktree", lambda *args, **kwargs: None)
    keys = (job["run_id"], job["token"])
    assert queue.update(*keys, "save", result) == {"owned": True}
    assert queue.update(*keys, "finish", None) == {"owned": True}
    assert queue.ready() == []
    assert queue.claim("exp_1") == {"tracked": True}
    assert (artifact / "writeup.md").read_text() == "# Findings\n"
    with closing(db_cli.get_connection(db_path=queue.db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experiment_literature").fetchone()[0] == 1


def test_discovers_legacy_approved_results_and_skips_manual_and_already_synthesized(queue):
    experiment(queue, "exp_late", status="COMPLETED", job=False)
    experiment(queue, "exp_manual", status="COMPLETED", job=False, approval_mode="manual")
    finished = experiment(queue, "exp_finished", status="COMPLETED", job=False)
    (finished / "writeup.md").write_text("Already done", encoding="utf-8")
    assert queue.ready() == ["exp_late"]
    assert queue.ready() == ["exp_late"]
    with closing(db_cli.get_connection(db_path=queue.db)) as conn:
        assert [row[0] for row in conn.execute("SELECT exp_id FROM synthesis_jobs")] == ["exp_late"]


def test_claim_rejects_telemetry_from_another_run_of_the_same_commit(queue):
    artifact = experiment(queue, "exp_1", status="COMPLETED")
    telemetry = artifact / "telemetry.json"
    payload = json.loads(telemetry.read_text(encoding="utf-8"))
    telemetry.write_text(json.dumps({**payload, "run_id": "another-run"}), encoding="utf-8")
    with pytest.raises(ValueError, match="different benchmark run"):
        queue.claim("exp_1")
    telemetry.write_text(json.dumps({**payload, "run_id": "exp_1"}), encoding="utf-8")
    assert queue.claim("exp_1")["job"]["run_id"] == "exp_1"
