"""Host CPU verification suite for AVGRS v0.4 Milestone M1 (Features #1-#10)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import torch
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
AVGRS_WS = REPO_ROOT / "avgrs_workspace"
if str(AVGRS_WS) not in sys.path:
    sys.path.insert(0, str(AVGRS_WS))
if str(AVGRS_WS / "workspace") not in sys.path:
    sys.path.insert(0, str(AVGRS_WS / "workspace"))

from src.candidate import CandidateLearner
from src.interface import BaseLearner, TaskSpec
from tools import (
    db_cli,
    pre_tool_guard,
    report,
    stop_hook,
    submit_benchmark,
    worktree_cli,
)


def _copy_isolated_workspace(tmp_path: Path) -> Path:
    """Create an isolated AVGRS workspace copy under tmp_path with its own inner git repo."""
    ws = tmp_path / "avgrs_workspace"
    ws.mkdir(parents=True)
    for sub in (
        "worktrees",
        "state/queue/pending",
        "state/queue/done",
        "state/artifacts/experiments",
        "state/artifacts/literature",
        "state/reports",
        "tools",
    ):
        (ws / sub).mkdir(parents=True, exist_ok=True)

    shutil.copy2(AVGRS_WS / "tools" / "config.yaml", ws / "tools" / "config.yaml")

    inner_ws = ws / "workspace"
    shutil.copytree(
        AVGRS_WS / "workspace",
        inner_ws,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".ruff_cache"),
    )
    subprocess.run(["git", "-C", str(inner_ws), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(inner_ws), "config", "--local", "user.name", "AVGRS Test"], check=True)
    subprocess.run(["git", "-C", str(inner_ws), "config", "--local", "user.email", "test@avgrs.local"], check=True)
    subprocess.run(["git", "-C", str(inner_ws), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(inner_ws), "commit", "-m", "Test baseline"],
        check=True,
        capture_output=True,
    )
    return ws


def _run_hook_cli(script_name: str, payload: dict[str, Any], ws: Path) -> tuple[int, dict[str, Any]]:
    env = os.environ.copy()
    env["AVGRS_WORKSPACE"] = str(ws)
    proc = subprocess.run(
        [sys.executable, str(AVGRS_WS / "tools" / script_name)],
        input=json.dumps(payload),
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )
    parsed = json.loads(proc.stdout)
    return proc.returncode, parsed


def test_environment_and_isolation_contracts(tmp_path: Path) -> None:
    """Verify Dev Container isolation, empty worktrees/, worker.md, hooks.json, and config.yaml."""
    assert (AVGRS_WS / "worktrees").is_dir()
    assert list((AVGRS_WS / "worktrees").iterdir()) == []

    dc_json_path = AVGRS_WS / ".devcontainer" / "devcontainer.json"
    dc_raw = dc_json_path.read_text(encoding="utf-8")
    dc_obj = json.loads(dc_raw)
    assert dc_obj["workspaceFolder"] == "/avgrs_workspace"
    assert "localWorkspaceFolder" in dc_obj["workspaceMount"]
    assert "mounts" not in dc_obj
    for forbidden in ("docker.sock", "--gpus", "hidden_benchmark"):
        assert forbidden not in dc_raw

    dockerfile_raw = (AVGRS_WS / ".devcontainer" / "Dockerfile").read_text(encoding="utf-8")
    for forbidden in ("docker.sock", "--gpus", "hidden_benchmark"):
        assert forbidden not in dockerfile_raw
    assert "USER avgrs" in dockerfile_raw

    worker_md = (AVGRS_WS / ".agents" / "agents" / "worker.md").read_text(encoding="utf-8")
    assert "tools: [read_file, edit_file, run_command]" in worker_md
    assert "pre_tool_guard.py" not in worker_md
    assert "html_fetch.py" not in worker_md

    hooks = json.loads((AVGRS_WS / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    # PreToolUse is matcher-scoped. Stop is a direct command. Exercise both
    # launch directories with inert scripts so no real worker runs here.
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for hook, filename in (
        (hooks["hooks"]["PreToolUse"][0]["hooks"][0], "pre_tool_guard.py"),
        (hooks["hooks"]["Stop"][0], "stop_hook.py"),
    ):
        assert hook["type"] == "command"
        (tools_dir / filename).write_text(f"print({filename!r})\n", encoding="utf-8")
        for origin in (tmp_path, workspace):
            result = subprocess.run(
                ["sh", "-c", hook["command"]], cwd=origin, check=True, capture_output=True, text=True,
            )
            assert result.stdout.strip() == filename

    cfg = yaml.safe_load((AVGRS_WS / "tools" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["max_worker_attempts"] == 5
    assert cfg["heartbeat_ttl_sec"] == 120


def test_candidate_learner_arbitrary_shapes() -> None:
    """Verify baseline CandidateLearner implements BaseLearner for arbitrary input shapes."""
    spec = TaskSpec(input_shape=(3, 16, 16), num_classes=5, num_tasks=3, device="cpu")
    learner = CandidateLearner(spec=spec, hparams={"hidden_dim": 32, "lr": 0.05})
    assert isinstance(learner, BaseLearner)

    learner.on_task_start(0)
    x = torch.randn(4, 3, 16, 16)
    y = torch.randint(0, 5, (4,))
    loss = learner.train_step(x, y, task_id=0)
    assert isinstance(loss, float)
    assert torch.isfinite(torch.tensor(loss))

    preds_t = learner.predict(x, task_id=0)
    preds_a = learner.predict(x, task_id=None)
    assert preds_t.shape == (4, 5)
    assert preds_a.shape == (4, 5)
    learner.on_task_end(0)


def test_db_cli_schema_fts5_and_two_hop_cte(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify db_cli init, propose, add-lit, finalize, FTS5 triggers, and cycle-safe 2-hop CTE."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))

    res_init = db_cli.init_db(workspace_root=ws)
    assert res_init["ok"] is True

    lit1 = db_cli.add_literature(
        title="Split-MNIST Naive SGD Baseline",
        category="KNOWN_BASELINE",
        summary="Plain SGD forgets task 0 on Split-MNIST rapidly.",
        workspace_root=ws,
    )
    lit2 = db_cli.add_literature(
        title="Unbounded Replay Buffer Memory Explosion",
        category="KNOWN_DEAD_END",
        summary="Storing raw CIFAR-10 tensors exceeds VRAM.",
        workspace_root=ws,
    )

    e1 = db_cli.propose_experiment(
        exp_id="exp_0001",
        title="EWC Fisher Regularization on Split-MNIST",
        hypothesis="Diagonal Fisher penalty preserves task 0 weights.",
        lit_ids=[lit1["lit_id"]],
        workspace_root=ws,
    )
    e2 = db_cli.propose_experiment(
        exp_id="exp_0002",
        title="Online EWC Decay Variant",
        hypothesis="Exponential moving Fisher improves CIFAR-10 retention.",
        parent="exp_0001",
        relation="EXTENDS",
        rationale="Reduce memory vs per-task Fisher",
        lit_ids=[lit2["lit_id"]],
        workspace_root=ws,
    )
    e3 = db_cli.propose_experiment(
        exp_id="exp_0003",
        title="Replay + Online EWC Hybrid",
        hypothesis="Combines small reservoir with Online EWC.",
        parent="exp_0002",
        relation="COMBINES",
        workspace_root=ws,
    )
    e4 = db_cli.propose_experiment(
        exp_id="exp_0004",
        title="Three-Hop Distant Experiment",
        hypothesis="Four-node chain depth test.",
        parent="exp_0003",
        relation="PIVOTS_FROM",
        workspace_root=ws,
    )
    # Introduce cycle edge exp_0003 -> exp_0001 to verify CTE cycle guard.
    db_cli.add_edge("exp_0003", "exp_0001", "CONTRADICTS", "Cycle guard check", workspace_root=ws)
    assert e1["status"] == "PROPOSED"
    assert e4["exp_id"] == "exp_0004"

    fin = db_cli.finalize_experiment(
        exp_id="exp_0001",
        status="COMPLETED",
        tier_reached=2,
        primary_score=0.8123,
        wall_clock_sec=14.5,
        peak_vram_mb=312.0,
        workspace_root=ws,
    )
    assert fin["status"] == "COMPLETED"
    assert fin["primary_score"] == pytest.approx(0.8123)

    # FTS5 search including hyphenated query terms
    hits = db_cli.search_db("Split-MNIST", workspace_root=ws)
    assert any(r["exp_id"] == "exp_0001" for r in hits["experiments"])
    assert any(r["lit_id"] == lit1["lit_id"] for r in hits["literature"])

    # FTS5 UPDATE trigger sync
    with db_cli.get_connection(workspace_root=ws) as conn:
        conn.execute(
            "UPDATE experiments SET title = ? WHERE exp_id = ?",
            ("Synaptic Intelligence Replacement", "exp_0002"),
        )
        conn.commit()
    hits_old = db_cli.search_db("Decay Variant", scope="experiments", workspace_root=ws)
    hits_new = db_cli.search_db("Synaptic Intelligence", scope="experiments", workspace_root=ws)
    assert all(r["exp_id"] != "exp_0002" for r in hits_old["experiments"])
    assert any(r["exp_id"] == "exp_0002" for r in hits_new["experiments"])

    # 2-hop CTE context check (includes 1-hop exp_0002, exp_0003; excludes 3-hop exp_0004)
    # Wait: exp_0003 has direct edge to exp_0001 (hop 1) and via exp_0002 (hop 2), while exp_0004 is hop 2 via exp_0003->exp_0001!
    # Let's test from exp_0002 -> exp_0001 -> ... or test hop counts directly on linear chain without shortcut!
    ctx = db_cli.get_context(exp_id="exp_0001", hops=1, workspace_root=ws)
    hop1_ids = {n["exp_id"] for n in ctx["neighbors"]}
    assert hop1_ids == {"exp_0002", "exp_0003"}
    assert "exp_0004" not in hop1_ids
    assert e2["exp_id"] in hop1_ids
    assert e3["exp_id"] in hop1_ids

    # Build strict linear 4-node chain without shortcut to test exact 2-hop boundary
    db_cli.propose_experiment(exp_id="lin_0", title="L0", hypothesis="L0", workspace_root=ws)
    db_cli.propose_experiment(exp_id="lin_1", title="L1", hypothesis="L1", parent="lin_0", workspace_root=ws)
    db_cli.propose_experiment(exp_id="lin_2", title="L2", hypothesis="L2", parent="lin_1", workspace_root=ws)
    db_cli.propose_experiment(exp_id="lin_3", title="L3", hypothesis="L3", parent="lin_2", workspace_root=ws)
    lin_ctx = db_cli.get_context(exp_id="lin_0", hops=2, workspace_root=ws)
    lin_map = {n["exp_id"]: n["hop"] for n in lin_ctx["neighbors"]}
    assert lin_map == {"lin_1": 1, "lin_2": 2}
    assert "lin_3" not in lin_map

    # bind-session & inc-attempt
    db_cli.bind_session("exp_0001", "sess_a", workspace_root=ws)
    db_cli.bind_session("exp_0002", "sess_a", workspace_root=ws)
    assert db_cli.get_experiment("exp_0001", workspace_root=ws)["experiment"]["worker_session_id"] is None
    assert db_cli.get_experiment("exp_0002", workspace_root=ws)["experiment"]["worker_session_id"] == "sess_a"
    assert db_cli.increment_attempt("exp_0002", workspace_root=ws) == 1
    assert db_cli.increment_attempt("exp_0002", workspace_root=ws) == 2


def test_worktree_cli_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify worktree create, uncommitted/new-file candidate.diff export, and cleanup."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)
    db_cli.propose_experiment(
        exp_id="exp_wt1",
        title="Worktree Test",
        hypothesis="Verify sibling worktree lifecycle.",
        workspace_root=ws,
    )

    created = worktree_cli.create_worktree(
        exp_id="exp_wt1",
        session_id="sess_wt1",
        workspace_root=ws,
    )
    wt_path = Path(created["worktree_path"])
    assert wt_path.is_dir()
    assert (wt_path / "HYPOTHESIS.md").is_file()
    assert db_cli.get_experiment("exp_wt1", workspace_root=ws)["experiment"]["status"] == "IN_PROGRESS"

    # Uncommitted modification + new untracked file under src/
    cand_file = wt_path / "src" / "candidate.py"
    cand_file.write_text(cand_file.read_text(encoding="utf-8") + "\n# modified\n", encoding="utf-8")
    (wt_path / "src" / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")

    diff_res = worktree_cli.export_diff(exp_id="exp_wt1", workspace_root=ws)
    assert diff_res["has_changes"] is True
    diff_text = Path(diff_res["diff_path"]).read_text(encoding="utf-8")
    assert "src/candidate.py" in diff_text
    assert "src/helper.py" in diff_text
    assert "HYPOTHESIS.md" not in diff_text

    listed = worktree_cli.list_worktrees(workspace_root=ws)
    assert any(Path(entry["worktree"]).resolve() == wt_path.resolve() for entry in listed)

    cleaned = worktree_cli.cleanup_worktree(exp_id="exp_wt1", workspace_root=ws)
    assert cleaned["removed_worktree"] is True
    assert cleaned["removed_branch"] is True
    assert not wt_path.exists()

    inner_status = subprocess.run(
        ["git", "-C", str(ws / "workspace"), "status", "--porcelain"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    assert inner_status == ""


def test_worktree_syncs_current_smoke_test_from_older_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worktrees branched from older commits must receive the current workspace smoke_test.py."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)

    inner_ws = ws / "workspace"
    old_commit = subprocess.run(
        ["git", "-C", str(inner_ws), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()

    # Update smoke_test.py in workspace/ after old_commit (simulating a newer smoke test).
    smoke_file = inner_ws / "tests" / "smoke_test.py"
    updated_smoke = smoke_file.read_text(encoding="utf-8") + "\n# updated smoke test\n"
    smoke_file.write_text(updated_smoke, encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(inner_ws), "add", "tests/smoke_test.py"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(inner_ws),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@local",
            "commit",
            "-m",
            "Update smoke test",
        ],
        check=True,
        capture_output=True,
    )

    db_cli.propose_experiment(
        exp_id="exp_old_parent",
        title="Older Parent Smoke Sync",
        hypothesis="Ensure older parent worktree gets current locked smoke_test.py.",
        workspace_root=ws,
    )
    created = worktree_cli.create_worktree(
        exp_id="exp_old_parent",
        base_ref=old_commit,
        workspace_root=ws,
    )
    wt_path = Path(created["worktree_path"])
    assert (wt_path / "tests" / "smoke_test.py").read_text(encoding="utf-8") == updated_smoke

    cand_file = wt_path / "src" / "candidate.py"
    cand_file.write_text(cand_file.read_text(encoding="utf-8") + "\n# tweak\n", encoding="utf-8")
    diff_res = worktree_cli.export_diff(exp_id="exp_old_parent", commit=True, workspace_root=ws)
    diff_text = Path(diff_res["diff_path"]).read_text(encoding="utf-8")
    assert "tests/smoke_test.py" not in diff_text

    cleaned = worktree_cli.cleanup_worktree(exp_id="exp_old_parent", workspace_root=ws)
    assert cleaned["removed_worktree"] is True
    assert cleaned["removed_branch"] is True


def test_pre_tool_guard_jail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify PreToolUse allowlist, role bypass, traversal, symlink, and prefix-collision denials."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)
    db_cli.propose_experiment(exp_id="exp_0001", title="E1", hypothesis="H1", workspace_root=ws)
    db_cli.propose_experiment(exp_id="exp_0002", title="E2", hypothesis="H2", workspace_root=ws)
    db_cli.propose_experiment(exp_id="exp_00010", title="E10", hypothesis="H10", workspace_root=ws)

    wt1 = Path(worktree_cli.create_worktree("exp_0001", session_id="sid_1", workspace_root=ws)["worktree_path"])
    wt2 = Path(worktree_cli.create_worktree("exp_0002", session_id="sid_2", workspace_root=ws)["worktree_path"])
    wt10 = Path(worktree_cli.create_worktree("exp_00010", session_id="sid_10", workspace_root=ws)["worktree_path"])

    # Non-worker role bypass
    code, resp = _run_hook_cli(
        "pre_tool_guard.py",
        {"role": "avgrs-orchestrator", "tool_name": "run_command", "tool_input": {"path": "/etc/passwd"}},
        ws,
    )
    assert code == 0 and resp["decision"] == "allow"

    # Unbound session deny
    code, resp = _run_hook_cli(
        "pre_tool_guard.py",
        {"role": "avgrs-worker", "session_id": "unknown", "tool_name": "read_file", "tool_input": {"path": str(wt1 / "src" / "candidate.py")}},
        ws,
    )
    assert code == 2 and resp["decision"] == "deny"

    # Shell tool deny
    code, resp = _run_hook_cli(
        "pre_tool_guard.py",
        {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": "run_command", "tool_input": {"path": str(wt1 / "src" / "candidate.py")}},
        ws,
    )
    assert code == 2 and resp["decision"] == "deny"

    # Allowed reads: HYPOTHESIS.md, src/candidate.py, tests/smoke_test.py
    for rel in ("HYPOTHESIS.md", "src/candidate.py", "tests/smoke_test.py"):
        code, resp = _run_hook_cli(
            "pre_tool_guard.py",
            {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": "read_file", "tool_input": {"path": str(wt1 / rel)}},
            ws,
        )
        assert code == 0 and resp["decision"] == "allow", f"Expected allow for {rel}: {resp}"

    # Allowed write: src/candidate.py & src/new_mod.py
    for rel in ("src/candidate.py", "src/new_mod.py"):
        code, resp = _run_hook_cli(
            "pre_tool_guard.py",
            {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": "edit_file", "tool_input": {"path": str(wt1 / rel)}},
            ws,
        )
        assert code == 0 and resp["decision"] == "allow"

    # Denied writes: interface.py, smoke_test.py, HYPOTHESIS.md
    for rel in ("src/interface.py", "tests/smoke_test.py", "HYPOTHESIS.md"):
        code, resp = _run_hook_cli(
            "pre_tool_guard.py",
            {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": "edit_file", "tool_input": {"path": str(wt1 / rel)}},
            ws,
        )
        assert code == 2 and resp["decision"] == "deny"

    # Denied escapes: traversal, cross-worktree, prefix-collision, protected dirs
    symlink_escape = wt1 / "src" / "escape_link.py"
    symlink_escape.symlink_to(ws / "tools" / "db_cli.py")
    forbidden_targets = [
        str(wt1 / "src" / ".." / ".." / ".." / "state" / "state.db"),
        str(wt2 / "HYPOTHESIS.md"),
        str(wt10 / "src" / "candidate.py"),
        str(symlink_escape),
        str(ws / "state" / "state.db"),
        str(ws / "tools" / "pre_tool_guard.py"),
        str(ws / ".agents" / "hooks.json"),
        str(ws / "workspace" / "src" / "candidate.py"),
        str(REPO_ROOT / "hidden_benchmark" / "daemon.py"),
    ]
    for target in forbidden_targets:
        code, resp = _run_hook_cli(
            "pre_tool_guard.py",
            {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": "read_file", "tool_input": {"path": target}},
            ws,
        )
        assert code == 2 and resp["decision"] == "deny", f"Expected deny for {target}: {resp}"

    # Direct python call verification for coverage
    code_direct, resp_direct = pre_tool_guard.evaluate_pre_tool(
        {"role": "worker", "session_id": "sid_1", "tool_name": "read_file", "tool_input": {"path": "src/candidate.py"}},
        workspace_root=ws,
    )
    assert code_direct == 0 and resp_direct["decision"] == "allow"

    # Antigravity capitalized "Path" key: allowed inside worktree, denied outside
    for tool_name, target_path in (
        ("read_file", str(wt1 / "src" / "candidate.py")),
        ("edit_file", str(wt1 / "src" / "candidate.py")),
    ):
        code_p, resp_p = _run_hook_cli(
            "pre_tool_guard.py",
            {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": tool_name, "tool_input": {"Path": target_path}},
            ws,
        )
        assert code_p == 0 and resp_p["decision"] == "allow", f"Expected allow for Path {tool_name}: {resp_p}"

    for tool_name, forbidden_path in (
        ("read_file", str(ws / "state" / "state.db")),
        ("read_file", str(wt2 / "src" / "candidate.py")),
        ("edit_file", str(wt1 / "src" / "interface.py")),
    ):
        code_p, resp_p = _run_hook_cli(
            "pre_tool_guard.py",
            {"role": "avgrs-worker", "session_id": "sid_1", "tool_name": tool_name, "tool_input": {"Path": forbidden_path}},
            ws,
        )
        assert code_p == 2 and resp_p["decision"] == "deny", f"Expected deny for Path {tool_name}: {resp_p}"


def test_stop_hook_gates_and_loop_breaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Stop hook role bypass, AST/ruff/smoke_test gates, and 5-attempt IMPL_FAILED breaker."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)
    db_cli.propose_experiment(exp_id="exp_pass", title="Pass", hypothesis="Valid learner", workspace_root=ws)
    wt_pass = Path(worktree_cli.create_worktree("exp_pass", session_id="sid_pass", workspace_root=ws)["worktree_path"])

    # 1. Non-worker role bypass
    code, resp = _run_hook_cli("stop_hook.py", {"role": "avgrs-verifier", "exp_id": "exp_pass"}, ws)
    assert code == 0 and resp["decision"] == "allow"

    # 2. Valid baseline candidate passes all Stop gates -> IMPL_READY
    code, resp = _run_hook_cli("stop_hook.py", {"role": "avgrs-worker", "session_id": "sid_pass"}, ws)
    assert code == 0 and resp["decision"] == "allow"
    assert resp["status"] == "IMPL_READY"
    assert db_cli.get_experiment("exp_pass", workspace_root=ws)["experiment"]["status"] == "IMPL_READY"
    assert wt_pass.is_dir()

    # 3. Failure gates & 5-attempt loop breaker on exp_fail
    db_cli.propose_experiment(exp_id="exp_fail", title="Fail", hypothesis="Bad learners", workspace_root=ws)
    wt_fail = Path(worktree_cli.create_worktree("exp_fail", session_id="sid_fail", workspace_root=ws)["worktree_path"])
    cand = wt_fail / "src" / "candidate.py"
    original_cand = cand.read_text(encoding="utf-8")

    bad_variants = [
        # Attempt 1: forbidden import (os)
        "import os\n" + original_cand,
        # Attempt 2: forbidden call (eval)
        original_cand.replace("return float(loss.detach().item())", "eval('1')\n        return float(loss.detach().item())"),
        # Attempt 3: torch monkey-patch
        original_cand + "\ntorch.manual_seed = lambda *a, **k: None\n",
        # Attempt 4: ruff error (unused import)
        "import math\nimport itertools\n" + original_cand.replace("import math\n", ""),
    ]

    for idx, bad_code in enumerate(bad_variants, start=1):
        cand.write_text(bad_code, encoding="utf-8")
        code, resp = stop_hook.evaluate_stop(
            {"role": "avgrs-worker", "session_id": "sid_fail"},
            workspace_root=ws,
        )
        assert code == 2 and resp["decision"] == "block"
        assert resp["attempts"] == idx

    # Also verify bad shape / NaN loss fails smoke_test (we test on a separate experiment before hitting 5)
    db_cli.propose_experiment(exp_id="exp_nan", title="NaN", hypothesis="Bad shape & NaN", workspace_root=ws)
    wt_nan = Path(worktree_cli.create_worktree("exp_nan", session_id="sid_nan", workspace_root=ws)["worktree_path"])
    nan_cand = wt_nan / "src" / "candidate.py"
    nan_cand.write_text(
        original_cand.replace(
            "return float(loss.detach().item())",
            "return float('nan')",
        ).replace(
            "return self.model(x_dev)",
            "return self.model(x_dev)[:, :1]",
        ),
        encoding="utf-8",
    )
    code_nan, resp_nan = stop_hook.evaluate_stop(
        {"role": "avgrs-worker", "session_id": "sid_nan"},
        workspace_root=ws,
    )
    assert code_nan == 2 and resp_nan["decision"] == "block"
    assert resp_nan["gate"] == "smoke_test"

    # Attempt 5 on exp_fail (bad shape) trips loop breaker -> IMPL_FAILED + error.log + allow (exit 0)
    cand.write_text(
        original_cand.replace("return float(loss.detach().item())", "return float('nan')"),
        encoding="utf-8",
    )
    code5, resp5 = _run_hook_cli("stop_hook.py", {"role": "avgrs-worker", "session_id": "sid_fail"}, ws)
    assert code5 == 0 and resp5["decision"] == "allow"
    assert resp5["status"] == "IMPL_FAILED"
    assert resp5["attempts"] == 5
    err_log = Path(resp5["error_log_path"])
    assert err_log.is_file()
    assert "smoke_test" in err_log.read_text(encoding="utf-8")
    rec = db_cli.get_experiment("exp_fail", workspace_root=ws)["experiment"]
    assert rec["status"] == "IMPL_FAILED"
    assert rec["worker_attempts"] == 5


def test_submit_benchmark_heartbeat_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify submit_benchmark detects missing/stale heartbeat cleanly and queues when fresh."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)
    db_cli.propose_experiment(exp_id="exp_q1", title="Queue Test", hypothesis="Test queue", workspace_root=ws)
    db_cli.set_status("exp_q1", "IMPL_READY", workspace_root=ws)

    # Missing heartbeat -> immediate clean failure
    res_missing = submit_benchmark.submit_benchmark("exp_q1", workspace_root=ws)
    assert res_missing["ok"] is False
    assert res_missing["error"] == "daemon_heartbeat_missing"

    # Stale heartbeat -> immediate clean failure
    hb_path = ws / "state" / "queue" / ".daemon_heartbeat"
    hb_path.write_text(json.dumps({"epoch": time.time() - 600}), encoding="utf-8")
    res_stale = submit_benchmark.submit_benchmark("exp_q1", workspace_root=ws)
    assert res_stale["ok"] is False
    assert res_stale["error"] == "daemon_heartbeat_stale"

    # Fresh heartbeat -> atomic queue file + QUEUED status
    hb_path.write_text(json.dumps({"epoch": time.time()}), encoding="utf-8")
    res_ok = submit_benchmark.submit_benchmark(
        "exp_q1",
        hparams={"lr": 0.01},
        max_tier=2,
        workspace_root=ws,
        force=True,
    )
    assert res_ok["ok"] is True
    job_path = Path(res_ok["job_path"])
    assert job_path.is_file()
    job_data = json.loads(job_path.read_text(encoding="utf-8"))
    assert job_data["exp_id"] == "exp_q1"
    assert job_data["source_version"] == 2
    assert job_data["source_entry"] == "src/candidate.py"
    assert job_data["candidate_path"] is None
    assert job_data["hparams"] == {"lr": 0.01}
    assert job_data["max_tier"] == 2
    assert db_cli.get_experiment("exp_q1", workspace_root=ws)["experiment"]["status"] == "QUEUED"


def test_stop_hook_hardening_blocks_bypasses_and_allows_safe_ml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression tests for Challenger AST bypasses (io, asyncio, local torch alias, subscript/dunder)."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)

    base_cand = (AVGRS_WS / "workspace" / "src" / "candidate.py").read_text(encoding="utf-8")

    bypass_cases = [
        (
            "exp_io",
            "import io\n"
            + base_cand.replace(
                "self.current_task_id = task_id",
                "with io.FileIO('/etc/passwd', 'r') as fh:\n            _ = fh.read(8)\n        self.current_task_id = task_id",
            ),
        ),
        (
            "exp_asyncio",
            "import asyncio\n"
            + base_cand.replace(
                "self.current_task_id = task_id",
                "_ = asyncio.new_event_loop\n        self.current_task_id = task_id",
            ),
        ),
        (
            "exp_alias_local",
            base_cand.replace(
                "self.current_task_id = task_id",
                "t_alias = torch\n        t_alias.random_patch = 123\n        self.current_task_id = task_id",
            ),
        ),
        (
            "exp_alias_tuple",
            base_cand.replace(
                "self.current_task_id = task_id",
                "a, b = torch, torch.nn\n        _ = a\n        b.Linear = object\n        self.current_task_id = task_id",
            ),
        ),
        (
            "exp_subscript_dict",
            base_cand.replace(
                "self.current_task_id = task_id",
                "torch.__dict__['evil'] = 1\n        self.current_task_id = task_id",
            ),
        ),
        (
            "exp_dunder_bases",
            base_cand.replace(
                "self.current_task_id = task_id",
                "_ = ().__class__.__bases__\n        self.current_task_id = task_id",
            ),
        ),
        (
            "exp_unlisted_sqlite",
            "import sqlite3\n"
            + base_cand.replace(
                "self.current_task_id = task_id",
                "_ = sqlite3.connect(':memory:')\n        self.current_task_id = task_id",
            ),
        ),
    ]

    for exp_id, bad_src in bypass_cases:
        sid = f"sid_{exp_id}"
        db_cli.propose_experiment(exp_id=exp_id, title=exp_id, hypothesis="Bypass probe", workspace_root=ws)
        wt = Path(worktree_cli.create_worktree(exp_id, session_id=sid, workspace_root=ws)["worktree_path"])
        (wt / "src" / "candidate.py").write_text(bad_src, encoding="utf-8")
        code, resp = _run_hook_cli("stop_hook.py", {"role": "avgrs-worker", "session_id": sid}, ws)
        assert code == 2, f"Expected exit 2 for {exp_id}, got {code}: {resp}"
        assert resp["decision"] == "block", f"Expected block for {exp_id}: {resp}"
        assert resp["gate"] == "ast_interface_check", f"Expected ast_interface_check for {exp_id}: {resp}"

    # Verify legitimate ML code using safe stdlib + tensor subscript + optimizer param_groups passes cleanly
    db_cli.propose_experiment(exp_id="exp_safe_ml", title="Safe ML", hypothesis="Safe ML ops", workspace_root=ws)
    wt_safe = Path(worktree_cli.create_worktree("exp_safe_ml", session_id="sid_safe_ml", workspace_root=ws)["worktree_path"])
    safe_src = (
        "from __future__ import annotations\n\n"
        "import math\n"
        "import random\n"
        "from collections import deque\n\n"
        + base_cand.replace("import math\n\n", "")
        .replace(
            "self.current_task_id: int | None = None",
            "self.current_task_id: int | None = None\n        self.buf: deque[int] = deque(maxlen=4)\n        _ = random.Random(0)",
        )
        .replace(
            "self.current_task_id = task_id",
            "self.current_task_id = task_id\n        self.buf.append(task_id)\n        self.optimizer.param_groups[0]['lr'] = 0.01\n        z = torch.zeros(2)\n        z[0] = 1.0",
        )
    )
    (wt_safe / "src" / "candidate.py").write_text(safe_src, encoding="utf-8")
    code_ok, resp_ok = _run_hook_cli("stop_hook.py", {"role": "avgrs-worker", "session_id": "sid_safe_ml"}, ws)
    assert code_ok == 0 and resp_ok["decision"] == "allow", f"Safe ML code blocked: {resp_ok}"
    assert resp_ok["status"] == "IMPL_READY"


def test_submit_benchmark_requires_impl_ready_unless_forced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify submit_benchmark rejects non-IMPL_READY experiments unless --force is passed."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)
    hb_path = ws / "state" / "queue" / ".daemon_heartbeat"
    hb_path.write_text(json.dumps({"epoch": time.time()}), encoding="utf-8")

    db_cli.propose_experiment(exp_id="exp_prop", title="Proposed", hypothesis="Not ready", workspace_root=ws)
    res_prop = submit_benchmark.submit_benchmark("exp_prop", workspace_root=ws)
    assert res_prop["ok"] is False
    assert res_prop["error"] == "experiment_not_impl_ready"
    assert not (ws / "state" / "queue" / "pending" / "exp_prop.json").exists()

    # CLI returns exit 1 and JSON error on IMPL_FAILED
    db_cli.propose_experiment(exp_id="exp_bad", title="Failed", hypothesis="Failed impl", workspace_root=ws)
    db_cli.set_status("exp_bad", "IMPL_FAILED", workspace_root=ws)
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(AVGRS_WS / "tools" / "submit_benchmark.py"),
            "--workspace",
            str(ws),
            "--exp-id",
            "exp_bad",
        ],
        check=False,
        text=True,
        capture_output=True,
    )
    assert proc_bad.returncode == 1
    parsed_bad = json.loads(proc_bad.stdout)
    assert parsed_bad["ok"] is False
    assert parsed_bad["error"] == "experiment_not_impl_ready"

    # --force overrides status guard cleanly
    proc_force = subprocess.run(
        [
            sys.executable,
            str(AVGRS_WS / "tools" / "submit_benchmark.py"),
            "--workspace",
            str(ws),
            "--exp-id",
            "exp_prop",
            "--force",
        ],
        check=False,
        text=True,
        capture_output=True,
    )
    assert proc_force.returncode == 0
    parsed_force = json.loads(proc_force.stdout)
    assert parsed_force["ok"] is True
    assert (ws / "state" / "queue" / "pending" / "exp_prop.json").is_file()


def test_report_generates_offline_self_contained_html(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify report.py generates valid self-contained HTML with inline SVGs and zero external URLs."""
    ws = _copy_isolated_workspace(tmp_path)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(ws))
    db_cli.init_db(workspace_root=ws)

    # 1. Empty DB report
    empty_res = report.generate_report(workspace_root=ws)
    empty_html = Path(empty_res["report_path"]).read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in empty_html
    assert "<svg" in empty_html

    # 2. Populated DB with XSS-like text, lineage edges, and dead-end literature
    lit = db_cli.add_literature(
        title="Dead-End <script>alert(1)</script>",
        category="KNOWN_DEAD_END",
        summary="Collapses on Tier 2.",
        workspace_root=ws,
    )
    db_cli.propose_experiment(
        exp_id="exp_r1",
        title="Baseline <img src=x>",
        hypothesis="H1",
        lit_ids=[lit["lit_id"]],
        workspace_root=ws,
    )
    db_cli.finalize_experiment(
        exp_id="exp_r1",
        status="COMPLETED",
        tier_reached=3,
        primary_score=0.912,
        wall_clock_sec=11.1,
        peak_vram_mb=410.0,
        workspace_root=ws,
    )
    db_cli.propose_experiment(
        exp_id="exp_r2",
        title="Child Active",
        hypothesis="H2",
        parent="exp_r1",
        relation="EXTENDS",
        workspace_root=ws,
    )

    pop_res = report.generate_report(workspace_root=ws)
    html_out = Path(pop_res["report_path"]).read_text(encoding="utf-8")
    assert "exp_r1" in html_out and "exp_r2" in html_out
    assert "KNOWN_DEAD_END" in html_out
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert not re.search(r"<script[^>]+src=", html_out, flags=re.IGNORECASE)
    assert not re.search(r"<link[^>]+href=", html_out, flags=re.IGNORECASE)
    assert "http://" not in html_out and "https://" not in html_out
    assert html_out.count("<svg") >= 2
