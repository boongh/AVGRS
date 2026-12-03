"""Cover native Antigravity worker hook payloads and session claims."""

from __future__ import annotations

import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from avgrs_workspace.tools import db_cli, pre_tool_guard, stop_hook


def _experiment(root: Path, exp_id: str, status: str = "IN_PROGRESS") -> Path:
    db_cli.init_db(workspace_root=root)
    db_cli.propose_experiment(exp_id=exp_id, title=exp_id, hypothesis="Test", workspace_root=root)
    db_cli.set_status(exp_id=exp_id, status=status, workspace_root=root)
    src = root / "worktrees" / exp_id / "src"
    src.mkdir(parents=True)
    return src / "candidate.py"


def _pre_tool(root: Path, session: str, prompt: str, name: str, **args):
    return {
        "hookEventName": "PreToolUse",
        "conversationId": session,
        "lastUserInput": prompt,
        "cwd": str(root),
        "toolCall": {"name": name, "args": args},
    }


def test_worker_claim_finish_and_tool_scope(tmp_path):
    target = _experiment(tmp_path, "exp_0001")
    sibling = _experiment(tmp_path, "exp_0002")
    proposed = _experiment(tmp_path, "exp_0003", status="PROPOSED")

    def check(session, prompt, tool, **args):
        payload = _pre_tool(tmp_path, session, prompt, tool, **args)
        return pre_tool_guard.evaluate_pre_tool(payload, tmp_path)[1]["decision"]

    prompt = "[AVGRS_EXP_ID: exp_0001]\nImplement the learner."
    assert check("worker-one", prompt, "read_file", Path=str(target.relative_to(tmp_path))) == "allow"
    assert check("worker-one", "", "finish", result={"summary": "Done"}) == "allow"
    assert check("worker-one", "", "run_command", CommandLine="pwd") == "deny"
    assert check("worker-one", "", "edit_file", Path=str(sibling)) == "deny"
    assert check("worker-one", "", "edit_file", Path=str(target.with_name("interface.py"))) == "deny"
    assert check("worker-one", "[AVGRS_EXP_ID: exp_0002]", "finish") == "deny"
    assert check("worker-two", prompt, "read_file", Path=str(target)) == "deny"
    assert check("worker-two", "[AVGRS_EXP_ID: exp_0003]", "read_file", Path=str(proposed)) == "deny"
    assert check("worker-two", "[AVGRS_EXP_ID: invalid]", "finish") == "deny"
    assert check("researcher", "Review experiment history.", "run_command") == "allow"


def test_worker_scoped_html_fetch_allow_and_shell_bypasses(tmp_path, monkeypatch, capsys):
    _experiment(tmp_path, "exp_0001")
    prompt = "[AVGRS_EXP_ID: exp_0001]\nImplement the learner."

    def eval_cmd(tool, **args):
        payload = _pre_tool(tmp_path, "worker-one", prompt, tool, **args)
        return pre_tool_guard.evaluate_pre_tool(payload, tmp_path)

    for tool, args in (
        ("run_command", {"CommandLine": "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html"}),
        (
            "run_command",
            {
                "CommandLine": (
                    "python tools/html_fetch.py --url https://docs.python.org/3/library/math.html "
                    "--url=https://numpy.org/doc/stable/reference/ --max-chars 8000"
                )
            },
        ),
        ("bash", {"command": "python3 ../tools/html_fetch.py https://pytorch.org/docs/stable/optim.html"}),
    ):
        code, resp = eval_cmd(tool, **args)
        assert code == 0 and resp["decision"] == "allow", resp
        assert resp.get("mode") == "doc_fetch", resp

    denied_commands = [
        "pwd",
        "curl https://pytorch.org/docs/stable/nn.html",
        "python3 -c 'import os'",
        "python3 tools/db_cli.py list",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html; id",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html && ls",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html | cat",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html $(whoami)",
        "python3 tools/html_fetch.py --url https://arxiv.org/pdf/2401.12345.pdf",
        "python3 tools/html_fetch.py --url https://arxiv.org/pdf/2401.12345",
        "python3 tools/html_fetch.py --url file:///etc/passwd",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --db state/state.db",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --workspace /tmp",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --cache-dir /tmp",
        "python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html --force-refresh",
    ]
    for cmd in denied_commands:
        code, resp = eval_cmd("run_command", CommandLine=cmd)
        assert code == 2 and resp["decision"] == "deny", f"Expected deny for {cmd!r}: {resp}"

    monkeypatch.setenv("AVGRS_WORKSPACE", str(tmp_path))
    native_allow = _pre_tool(
        tmp_path,
        "worker-one",
        prompt,
        "run_command",
        CommandLine="python3 tools/html_fetch.py --url https://pytorch.org/docs/stable/nn.html",
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(native_allow)))
    assert pre_tool_guard.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "allow"
    assert set(out) <= {"decision", "reason", "permissionOverrides", "overwrite"}


def test_parallel_session_claim_has_one_owner(tmp_path):
    _experiment(tmp_path, "exp_0001")

    def claim(session):
        payload = _pre_tool(tmp_path, session, "[AVGRS_EXP_ID: exp_0001]", "finish")
        return pre_tool_guard.evaluate_pre_tool(payload, tmp_path)[1]["decision"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        decisions = list(executor.map(claim, ["worker-one", "worker-two"]))
    assert sorted(decisions) == ["allow", "deny"]
    exp = db_cli.get_experiment("exp_0001", workspace_root=tmp_path)["experiment"]
    assert exp["worker_session_id"] == ["worker-one", "worker-two"][decisions.index("allow")]


def test_pre_tool_guard_native_stdout_filters_metadata(tmp_path, monkeypatch, capsys):
    target = _experiment(tmp_path, "exp_0001")
    sibling = _experiment(tmp_path, "exp_0002")
    monkeypatch.setenv("AVGRS_WORKSPACE", str(tmp_path))

    allow_payload = _pre_tool(
        tmp_path,
        "worker-one",
        "[AVGRS_EXP_ID: exp_0001]\nImplement the learner.",
        "read_file",
        Path=str(target.relative_to(tmp_path)),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(allow_payload)))
    assert pre_tool_guard.main() == 0
    allow_out = json.loads(capsys.readouterr().out)
    assert allow_out["decision"] == "allow"
    assert set(allow_out) <= {"decision", "reason", "permissionOverrides", "overwrite"}

    deny_payload = _pre_tool(tmp_path, "worker-one", "", "edit_file", Path=str(sibling))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(deny_payload)))
    assert pre_tool_guard.main() == 0
    deny_out = json.loads(capsys.readouterr().out)
    assert deny_out["decision"] == "deny"
    assert set(deny_out) <= {"decision", "reason", "permissionOverrides", "overwrite"}


def test_stop_binds_and_uses_native_bounded_continuation(tmp_path, monkeypatch, capsys):
    _experiment(tmp_path, "exp_0001")
    monkeypatch.setenv("AVGRS_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(stop_hook, "check_ast_and_interface", lambda *args: (False, "Invalid learner"))
    payload = {
        "hookEventName": "Stop",
        "conversationId": "worker-one",
        "lastUserInput": "[AVGRS_EXP_ID: exp_0001]",
        "fullyIdle": True,
        "terminationReason": "TERMINAL_STEP_TYPE",
    }
    for attempt in range(1, 6):
        payload["continuationActive"] = attempt > 1
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert stop_hook.main() == 0
        result = json.loads(capsys.readouterr().out)
        assert set(result) <= {"decision", "reason"}
        assert (
            db_cli.get_experiment("exp_0001", workspace_root=tmp_path)["experiment"]["worker_attempts"]
            == attempt
        )
        assert result["decision"] == ("continue" if attempt < 5 else "allow")
        if attempt < 5:
            assert "Invalid learner" in result["reason"]

    exp = db_cli.get_experiment("exp_0001", workspace_root=tmp_path)["experiment"]
    assert exp["worker_session_id"] == "worker-one"
    assert exp["status"] == "IMPL_FAILED"
    assert stop_hook.evaluate_stop(payload, tmp_path)[1]["status"] == "IMPL_FAILED"
    assert db_cli.get_experiment("exp_0001", workspace_root=tmp_path)["experiment"]["worker_attempts"] == 5
