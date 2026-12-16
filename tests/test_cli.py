"""Dispatch the real command parsers without authentication or model calls."""

import json
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest

from avgrs_workspace.tools import cli


@pytest.mark.parametrize("backend", cli.BACKENDS)
@pytest.mark.parametrize("command", ["run", "resume", "check", "synthesize"])
def test_backend_dispatch(monkeypatch, capsys, command, backend):
    module = import_module(f"avgrs_workspace.tools.{backend}_workflow")

    async def simulate(options):
        assert options.mode == "pipelined"
        assert options.check_models == (command == "check" and backend == "api")
        assert options.check_auth == (command == "check" and backend != "api")
        assert options.resume_only == (command == "resume")
        assert options.synthesis_only == (command == "synthesize")
        assert options.goal == ("replay" if command == "run" else None)
        if command == "synthesize" and backend == "api":
            assert list(options.role_routes) == ["synthesizer"]
        return {"backend": backend}

    monkeypatch.setattr(module, f"run_{backend}", simulate)
    args = ["--goal", "replay"] if command == "run" else []
    assert cli.main([command, "--backend", backend, *args]) == 0
    assert json.loads(capsys.readouterr().out) == {"backend": backend}


@pytest.mark.parametrize("args", [
    ["run", "--goal", "test"],
    ["run", "--backend", "agy", "--backend", "api", "--goal", "test"],
    ["run", "--backend", "codex", "--goal", "test", "--mode", "staged"],
    ["resume", "--backend", "api", "--rounds", "2"],
    ["synthesize", "--backend", "codex", "--detach-benchmark"],
])
def test_reject_ambiguous_or_incompatible_invocations(args):
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2


@pytest.mark.parametrize("backend", cli.BACKENDS)
def test_workspace_goal_file(tmp_path, monkeypatch, backend):
    module = import_module(f"avgrs_workspace.tools.{backend}_workflow")
    (tmp_path / "tools").mkdir()
    config = tmp_path / "tools" / "config.yaml"
    config.write_text("goal_file: research.md\n")
    goal = tmp_path / "research.md"
    goal.write_text("Compare replay.\n\nKeep ≤ 500 examples.\n", encoding="utf-8")
    received = []

    async def simulate(options):
        received.append(options.goal)
        return {}

    monkeypatch.setattr(module, f"run_{backend}", simulate)
    args = ["run", "--backend", backend, "--workspace", str(tmp_path), "--model", "test"]
    assert cli.main(args) == 0
    goal.write_text("Revised goal")
    assert cli.main(args) == 0
    goal.unlink()
    assert cli.main([*args, "--goal", "One run"]) == 0
    assert received == [
        "Compare replay.\n\nKeep ≤ 500 examples.", "Revised goal", "One run",
    ]


@pytest.mark.parametrize("setting", [
    "", "goal_file: 42", "goal_file: missing.md", "goal_file: empty.md",
])
def test_invalid_goal_file(tmp_path, capsys, setting):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "config.yaml").write_text(setting)
    (tmp_path / "empty.md").write_text(" \n")
    with pytest.raises(SystemExit) as error:
        cli.main(["run", "--backend", "codex", "--workspace", str(tmp_path)])
    assert error.value.code == 2
    assert "goal_file" in capsys.readouterr().err


def test_standalone_goal_and_non_research_commands(tmp_path):
    from avgrs_workspace.tools import codex_workflow

    (tmp_path / "tools").mkdir()
    goal = tmp_path / "custom.md"
    (tmp_path / "tools" / "config.yaml").write_text(f"goal_file: {goal}\n")
    args = ["--workspace", str(tmp_path)]
    for command in ("resume", "synthesize", "check"):
        assert codex_workflow.parse_args(args, command=command).goal is None
    goal.write_text("Absolute path")
    assert codex_workflow.parse_args(args).goal == "Absolute path"


def test_watch_and_interrupted_round_exit_codes(monkeypatch):
    from avgrs_workspace.tools import agy_workflow

    async def simulate(options):
        assert options.watch_synthesis and not options.synthesis_only
        return {"rounds_completed": 1, "rounds_requested": 2}

    monkeypatch.setattr(agy_workflow, "run_agy", simulate)
    assert cli.main(["synthesize", "--watch", "--backend", "agy"]) == 1


def test_workspace_script_and_read_only_status(tmp_path):
    script = Path(cli.__file__)
    result = subprocess.run(
        [sys.executable, str(script), "status", "--workspace", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    assert json.loads(result.stdout)["database"]["health"] == "missing"
    assert not list(tmp_path.iterdir())


def test_overview_aliases_are_plain_and_offline(monkeypatch, capsys):
    monkeypatch.setattr(cli, "import_module", lambda name: pytest.fail(name))
    monkeypatch.setenv("COLUMNS", "80")
    for args in ([], ["help"], ["-h"], ["--help"]):
        assert cli.main(args) == 0
        assert capsys.readouterr().out == cli.format_help(80) + "\n"


@pytest.mark.parametrize("width", [32, 48, 60, 88])
def test_overview_fits_terminal(width):
    page = cli.format_help(width)
    assert max(map(len, page.splitlines())) <= width
    assert all(name in page for name in (*cli.COMMANDS, *cli.BACKENDS))
    assert "--rounds 5 --batch-size 3" in page
    assert "up to 15 slots" in " ".join(page.split())
    assert "SYNTHESIS ONLY" in page
    commands = " ".join(page.replace("\\", "").split())
    assert commands.count("avgrs synthesize --backend agy") == 2
    assert "avgrs synthesize --backend agy --watch" in commands
    capability, connections = page.split("MODEL CAPABILITY CHECK")[1].split("CONNECTION CHECKS")
    assert "paid requests" in " ".join(capability.split())
    assert "avgrs check --backend api" in capability
    for backend in ("codex", "agy"):
        assert f"avgrs check --backend {backend}" in connections


def test_backend_help_never_launches(monkeypatch, capsys):
    from avgrs_workspace.tools import agy_workflow

    monkeypatch.setattr(agy_workflow, "run_agy", lambda _: pytest.fail("launched"))
    with pytest.raises(SystemExit) as result:
        cli.main(["help", "run", "--backend", "agy"])
    assert result.value.code == 0
    assert "--agy-bin" in capsys.readouterr().out


@pytest.mark.parametrize("backend", cli.BACKENDS)
@pytest.mark.parametrize(("flags", "roles"), [
    (["--response"], ["researcher"]),
    (["--role", "worker"], ["worker"]),
    (["--full"], ["researcher", "worker", "verifier", "synthesizer"]),
])
def test_response_checks(monkeypatch, capsys, backend, flags, roles):
    from unittest.mock import AsyncMock, MagicMock

    module = import_module(f"avgrs_workspace.tools.{backend}_workflow")
    server = MagicMock()
    server.__aenter__.return_value = server
    server.start_thread = AsyncMock(return_value="thread")
    server.run_turn = AsyncMock(return_value={"ok": True})
    server.check_structured_output = AsyncMock(return_value={"ok": True})
    server.check_research_tools = AsyncMock()
    server.usage = {}
    transport = {"api": "ApiChat", "agy": "AgyAcp", "codex": "CodexAppServer"}[backend]
    monkeypatch.setattr(module, transport, lambda *args, **kwargs: server)
    monkeypatch.setenv("TEST_CHECK_KEY", "fake")
    extra = {"agy": ["--agy-bin", sys.executable], "codex": [],
             "api": ["--api-key-env", "TEST_CHECK_KEY", "--base-url", "https://openrouter.ai/api/v1"]}
    assert cli.main(["check", "--backend", backend, "--model", "test", *extra[backend], *flags]) == 0
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert list(checks) == roles
    assert all(result == {"model": "test", "response": {"ok": True}} for result in checks.values())
    if backend == "api":
        assert server.check_research_tools.await_count == int("--full" in flags)
        assert server.check_structured_output.await_count == len(roles)
    else:
        assert server.release_thread.call_count == len(roles)
        assert all(call.kwargs["probe"] for call in server.start_thread.await_args_list)


def test_invalid_response_releases_session(monkeypatch, capsys):
    from unittest.mock import AsyncMock

    from avgrs_workspace.tools import agy_workflow

    session = AsyncMock()
    session.run_turn.return_value = {"ok": 1}
    monkeypatch.setattr(agy_workflow, "AgyAcp", lambda *args: session)
    assert cli.main(["check", "--backend", "agy", "--agy-bin", sys.executable, "--response"]) == 1
    assert "researcher response check failed" in capsys.readouterr().err
    session.release_thread.assert_awaited_once()
