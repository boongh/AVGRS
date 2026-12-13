"""The queue must identify precisely the source that the verifier reviewed."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from avgrs_workspace.tools import agy_mcp, db_cli, submit_benchmark, worktree_cli
from avgrs_workspace.tools.agent_loop import AgentLoop
from avgrs_workspace.tools.review_source import ReviewSource


@pytest.fixture
def candidate(tmp_path):
    repo = tmp_path / "workspace"
    src = repo / "src"
    src.mkdir(parents=True)
    (src / "candidate.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "src"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@local",
                    "commit", "-qm", "baseline"], check=True)
    db_cli.init_db(workspace_root=tmp_path)
    db_cli.propose_experiment("Test", "Test helpers", exp_id="exp_test", workspace_root=tmp_path)
    wt = worktree_cli.create_worktree("exp_test", workspace_root=tmp_path)
    tree = Path(wt["worktree_path"])
    (tree / "src" / "candidate.py").write_text("from src.helper import value\n", encoding="utf-8")
    (tree / "src" / "helper.py").write_text("value = 2\n", encoding="utf-8")
    db_cli.set_status("exp_test", "IMPL_READY", workspace_root=tmp_path)
    diff = worktree_cli.export_diff("exp_test", commit=True, workspace_root=tmp_path)
    heartbeat = tmp_path / "state" / "queue" / ".daemon_heartbeat"
    heartbeat.parent.mkdir(exist_ok=True, parents=True)
    heartbeat.touch()
    return tree, diff


def test_verified_ticket_pins_reviewed_commit_and_survives_cleanup(tmp_path, candidate):
    tree, diff = candidate
    reviewed = diff["commit_hash"]
    report = Path(diff["review_diff_path"])
    approval = {"approved": True, "exp_id": "exp_test", "source_entry": "src/candidate.py",
                "commit_hash": reviewed, "reason": "Reviewed helper", "review_file": report.name}
    (report.parent / "verification.json").write_text(json.dumps(approval), encoding="utf-8")
    (tree / "src" / "helper.py").write_text("value = 99\n", encoding="utf-8")
    assert "+value = 2" in report.read_text(encoding="utf-8")
    result = submit_benchmark.submit_benchmark("exp_test", approved_commit=reviewed, workspace_root=tmp_path)
    ticket = result["job"]
    assert ticket["commit_hash"] == reviewed and ticket["approval_mode"] == "verifier"
    assert ticket["source_entry"] == "src/candidate.py" and ticket["source_version"] == 2
    assert ticket["benchmark_priority"] == "normal"
    assert ticket["candidate_path"] is None
    with pytest.raises(ValueError, match="QUEUED"):
        worktree_cli.export_diff("exp_test", commit=True, workspace_root=tmp_path)
    assert Path(diff["diff_path"]).read_bytes() == report.read_bytes()
    row = db_cli.get_experiment("exp_test", workspace_root=tmp_path)["experiment"]
    assert (row["status"], row["commit_hash"]) == ("QUEUED", reviewed)
    worktree_cli.cleanup_worktree("exp_test", workspace_root=tmp_path)
    pinned = f"refs/avgrs/benchmarks/{reviewed}:src/helper.py"
    assert subprocess.check_output(["git", "-C", str(tmp_path / "workspace"), "-c", "core.longpaths=true",
                                    "show", pinned]) == b"value = 2\n"
    Path(result["job_path"]).unlink()
    db_cli.finalize_experiment("exp_test", "COMPLETED", workspace_root=tmp_path)
    with pytest.raises(ValueError, match="pending synthesis or cleanup"):
        submit_benchmark.submit_benchmark("exp_test", force=True, workspace_root=tmp_path)


def test_missing_or_stale_approval_cannot_queue_a_research_job(tmp_path, candidate):
    tree, diff = candidate
    report = Path(diff["review_diff_path"])
    with pytest.raises(ValueError, match="approval is missing"):
        submit_benchmark.submit_benchmark("exp_test", workspace_root=tmp_path)
    approval = {"approved": False, "exp_id": "exp_test", "source_entry": "src/candidate.py",
                "commit_hash": diff["commit_hash"]}
    decision = report.parent / "verification.json"
    decision.write_text(json.dumps(approval), encoding="utf-8")
    with pytest.raises(ValueError, match="No verifier approval"):
        submit_benchmark.submit_benchmark("exp_test", workspace_root=tmp_path)
    approval["approved"] = True
    decision.write_text(json.dumps(approval), encoding="utf-8")
    with pytest.raises(ValueError, match="No verifier approval"):
        submit_benchmark.submit_benchmark("exp_test", candidate_path="worktrees/exp_test/src/helper.py",
                                          workspace_root=tmp_path)
    (tree / "src" / "helper.py").write_text("value = 3\n", encoding="utf-8")
    newer = worktree_cli.export_diff("exp_test", commit=True, workspace_root=tmp_path)
    assert newer["review_diff_path"] != str(report)
    assert "+value = 2" in report.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="revision has changed"):
        submit_benchmark.submit_benchmark("exp_test", workspace_root=tmp_path)
    assert not (tmp_path / "state" / "queue" / "pending" / "exp_test.json").exists()
    manual = submit_benchmark.submit_benchmark("exp_test", force=True, workspace_root=tmp_path)["job"]
    assert manual["commit_hash"] == newer["commit_hash"] and manual["approval_mode"] == "manual"


def test_parent_review_is_separate_from_cumulative_export(tmp_path, candidate):
    parent_tree, _ = candidate
    (parent_tree / "src" / "inherited.py").write_text(
        'DATA = """\n' + "inherited source line " * 10_000 + '\n"""\n', encoding="utf-8",
    )
    parent = worktree_cli.export_diff("exp_test", commit=True, workspace_root=tmp_path)
    db_cli.propose_experiment(
        "Child", "Change the parent helper", parent="exp_test", exp_id="exp_child",
        workspace_root=tmp_path,
    )
    child = worktree_cli.create_worktree(
        "exp_child", base_ref=parent["commit_hash"], workspace_root=tmp_path,
    )
    helper = Path(child["worktree_path"]) / "src" / "helper.py"
    helper.write_text("value = 3\n", encoding="utf-8")
    diff = worktree_cli.export_diff("exp_child", commit=True, workspace_root=tmp_path)
    parent_review = diff["parent_review"]
    assert parent_review["exp_id"] == "exp_test"
    assert parent_review["commit_hash"] == parent["commit_hash"]
    parent_path = Path(parent_review["diff_path"])
    assert "-value = 2\n+value = 3" in parent_path.read_text(encoding="utf-8")
    assert "src/candidate.py" not in parent_path.read_text(encoding="utf-8")
    assert Path(diff["diff_path"]).stat().st_size > 150_000
    assert diff["review_base_commit"] == parent["commit_hash"] and diff["review_has_changes"]
    assert Path(diff["review_diff_path"]) == parent_path
    loop = AgentLoop(
        tmp_path, None,
        {"paths": {"workspace_dir": tmp_path / "workspace",
                   "experiments_artifacts_dir": parent_path.parent.parent},
         "max_worker_attempts": 1},
        SimpleNamespace(pro_model="pro", flash_model="flash", agent_timeout_sec=10),
    )
    review_file = Path(diff["review_diff_path"]).name
    # The new helper is visible at the candidate SHA even after the worktree changes.
    helper.write_text("value = 99\n", encoding="utf-8")
    context = {"exp_id": "exp_child", "review_file": review_file, "commit_hash": diff["commit_hash"]}
    with pytest.raises(RuntimeError, match="SOURCE_FILE_SIZE_EXCEEDED"):
        loop.files_for_role("avgrs-verifier", context)
    loop.max_source_file_bytes = loop.max_repo_bytes = 300_000
    files = loop.files_for_role("avgrs-verifier", context)
    assert set(files) == {"HYPOTHESIS.md", review_file, "src/candidate.py", "src/helper.py", "src/inherited.py"}
    assert files[review_file] == parent_path.read_text(encoding="utf-8")
    assert files["src/candidate.py"] == "from src.helper import value\n"
    assert files["src/helper.py"] == "value = 3\n"
    assert files["src/inherited.py"] == (parent_tree / "src/inherited.py").read_text()
    assert loop.files_for_role("avgrs-verifier", context, reused=True) == {k: v for k, v in files.items() if k != "HYPOTHESIS.md"}

    repo = tmp_path / "workspace"
    source = ReviewSource(repo, diff["commit_hash"], diff["review_base_commit"])
    assert "src/inherited.py" in source.lookup({"revision": "seed"})["text"]
    excerpt = source.lookup({"revision": "candidate", "path": "src/inherited.py", "start_line": 2, "end_line": 2})
    assert excerpt["text"].startswith("2: inherited source line ")
    args = {"path": "src/helper.py", "start_line": 1, "end_line": 1}
    assert source.lookup({"revision": "candidate", **args})["text"] == "1: value = 3"
    assert source.lookup({"revision": "seed", **args})["text"] == "1: value = 2"
    assert "error" in source.lookup({"revision": parent["commit_hash"], **args})
    assert "error" in source.lookup({"revision": "seed", "path": "src/../.git/config"})
    assert "error" in source.lookup({"revision": "seed", "path": ".git/config"})
    assert source.lookup({"revision": "seed", **args, "end_line": 1000})["text"] == "1: value = 2"


def test_antigravity_verifier_mcp_uses_only_the_bound_source(tmp_path, candidate):
    _, diff = candidate
    scope = tmp_path / "scope.json"
    scope.write_text(json.dumps({
        "repo": str(tmp_path / "workspace"),
        "candidate": diff["commit_hash"],
        "seed": diff["review_base_commit"],
    }), encoding="utf-8")
    requests = [
        {"id": 1, "method": "tools/list"},
        {"id": 2, "method": "tools/call", "params": {
            "name": "read_review_source",
            "arguments": {"revision": "candidate", "path": "src/helper.py", "start_line": 1, "end_line": 1},
        }},
        {"id": 3, "method": "tools/call", "params": {
            "name": "search_experiments", "arguments": {"query": "replay"},
        }},
    ]
    response = subprocess.run(
        [sys.executable, agy_mcp.__file__, str(tmp_path), "verifier", str(scope)],
        input="\n".join(map(json.dumps, requests)) + "\n", text=True, check=True, capture_output=True,
    )
    tools, lookup, denied = [json.loads(line)["result"] for line in response.stdout.splitlines()]
    assert [tool["name"] for tool in tools["tools"]] == ["read_review_source", "read_tool_page"]
    assert json.loads(lookup["content"][0]["text"])["text"] == "1: value = 2"
    assert denied["isError"]


def test_synthesizer_receives_committed_src_tree_after_worktree_cleanup(tmp_path, candidate):
    tree, diff = candidate
    reviewed = diff["commit_hash"]
    report = Path(diff["review_diff_path"])
    approval = {"approved": True, "exp_id": "exp_test", "source_entry": "src/candidate.py",
                "commit_hash": reviewed, "reason": "Reviewed helper", "review_file": report.name}
    (report.parent / "verification.json").write_text(json.dumps(approval), encoding="utf-8")
    # Uncommitted edits in the worktree must not leak into the committed snapshot.
    (tree / "src" / "helper.py").write_text("value = 999\n", encoding="utf-8")
    (tree / "notes.txt").write_text("ignore me\n", encoding="utf-8")
    submit_benchmark.submit_benchmark("exp_test", approved_commit=reviewed, workspace_root=tmp_path)
    worktree_cli.cleanup_worktree("exp_test", workspace_root=tmp_path)
    assert not tree.exists()

    loop = AgentLoop(
        tmp_path, None,
        {"paths": {"workspace_dir": tmp_path / "workspace",
                   "experiments_artifacts_dir": tmp_path / "state" / "artifacts" / "experiments",
                   "db_path": tmp_path / "state" / "state.db"},
         "max_worker_attempts": 1},
        SimpleNamespace(pro_model="pro", flash_model="flash", agent_timeout_sec=10),
    )
    files = loop.files_for_role("avgrs-synthesizer", {"exp_id": "exp_test"})
    assert files["candidate.diff"] == Path(diff["diff_path"]).read_text(encoding="utf-8")
    assert files["src/candidate.py"] == "from src.helper import value\n"
    assert files["src/helper.py"] == "value = 2\n"
    assert "notes.txt" not in files


def test_synthesizer_handles_uncommitted_experiment_and_source_limits(tmp_path, candidate):
    _, diff = candidate
    db_cli.propose_experiment("Uncommitted", "Never passed gate", exp_id="exp_uncommitted", workspace_root=tmp_path)
    art_dir = tmp_path / "state" / "artifacts" / "experiments" / "exp_uncommitted"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "HYPOTHESIS.md").write_text("# Uncommitted\n", encoding="utf-8")

    loop = AgentLoop(
        tmp_path, None,
        {"paths": {"workspace_dir": tmp_path / "workspace",
                   "experiments_artifacts_dir": tmp_path / "state" / "artifacts" / "experiments",
                   "db_path": tmp_path / "state" / "state.db"},
         "max_worker_attempts": 1},
        SimpleNamespace(pro_model="pro", flash_model="flash", agent_timeout_sec=10),
    )
    uncommitted = loop.files_for_role("avgrs-synthesizer", {"exp_id": "exp_uncommitted"})
    assert uncommitted == {
        "HYPOTHESIS.md": "# Uncommitted\n",
        "candidate.diff": None,
        "telemetry.json": None,
        "error.log": None,
    }

    loop.max_source_file_bytes = 20
    with pytest.raises(RuntimeError, match="SOURCE_FILE_SIZE_EXCEEDED"):
        loop.files_for_role("avgrs-synthesizer", {"exp_id": "exp_test", "commit_hash": diff["commit_hash"]})
    loop.max_source_file_bytes = 100
    loop.max_repo_bytes = 30
    with pytest.raises(RuntimeError, match="REPO_SIZE_EXCEEDED"):
        loop.files_for_role("avgrs-synthesizer", {"exp_id": "exp_test"})
    loop.limits["max_diff_bytes"] = 5
    for read in (lambda: loop.parent_diff("exp_test"),
                 lambda: loop.files_for_role("avgrs-synthesizer", {"exp_id": "exp_test"})):
        with pytest.raises(RuntimeError, match=r"DIFF_SIZE_EXCEEDED.*exp_test/candidate.diff.*limit_bytes=5"):
            read()
    Path(diff["diff_path"]).unlink()
    with pytest.raises(RuntimeError, match="ARTIFACT_READ_FAILED"):
        loop.parent_diff("exp_test")
