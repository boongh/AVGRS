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
    ["run", "--backend", "agy"],
    ["resume", "--backend", "api", "--rounds", "2"],
    ["synthesize", "--backend", "codex", "--detach-benchmark"],
])
def test_reject_ambiguous_or_incompatible_invocations(args):
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2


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
