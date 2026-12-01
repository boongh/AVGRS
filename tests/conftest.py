"""Shared fixtures and opaque-box contract helpers for AVGRS v0.4 E2E tests."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
AVGRS_WORKSPACE = PROJECT_ROOT / "avgrs_workspace"
HIDDEN_BENCHMARK = PROJECT_ROOT / "hidden_benchmark"
VISUALS_DIR = PROJECT_ROOT / "visuals"
VENV_DIR = PROJECT_ROOT / ".venv"
VENV_PYTHON = VENV_DIR / "bin" / "python"
VENV_PYTEST = VENV_DIR / "bin" / "pytest"
VENV_RUFF = VENV_DIR / "bin" / "ruff"


def get_python_exe() -> str:
    """Return the project venv Python interpreter when available."""
    if VENV_PYTHON.exists():
        return str(VENV_PYTHON)
    return sys.executable


def get_pytest_cmd() -> list[str]:
    """Return the pytest command anchored to the project venv when available."""
    if VENV_PYTEST.exists():
        return [str(VENV_PYTEST)]
    return [get_python_exe(), "-m", "pytest"]


def get_ruff_cmd() -> list[str]:
    """Return the ruff command anchored to the project venv when available."""
    if VENV_RUFF.exists():
        return [str(VENV_RUFF)]
    return [get_python_exe(), "-m", "ruff"]


def strip_jsonc_comments(raw: str) -> str:
    """Strip // and /* */ comments from JSONC outside string literals."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_string = False
    escape = False
    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def load_jsonc(path: Path) -> Any:
    """Parse JSON or JSONC (with trailing commas / comments) cleanly."""
    cleaned = strip_jsonc_comments(path.read_text(encoding="utf-8"))
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return json.loads(cleaned)


def import_module_from_path(module_name: str, file_path: Path, sys_path_root: Path | None = None) -> ModuleType:
    """Dynamically import a Python module from an explicit file path."""
    assert file_path.is_file(), f"Expected Python file does not exist: {file_path}"
    added_path = False
    root_str = str(sys_path_root) if sys_path_root is not None else None
    if root_str is not None and root_str not in sys.path:
        sys.path.insert(0, root_str)
        added_path = True
    try:
        spec = importlib.util.spec_from_file_location(module_name, str(file_path))
        assert spec is not None and spec.loader is not None, f"Could not create module spec for {file_path}"
        mod = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added_path and root_str in sys.path:
            sys.path.remove(root_str)


@dataclasses.dataclass
class IsolatedWorkspace:
    """Handle to a tmp_path-isolated copy of avgrs_workspace/."""

    root: Path
    tools: Path
    workspace: Path
    worktrees: Path
    state: Path
    db_path: Path
    config_path: Path
    env: dict[str, str]

    def run_tool(
        self,
        script_name: str,
        args: list[str],
        *,
        stdin_text: str | None = None,
        cwd: Path | None = None,
        timeout: int = 30,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        script = self.tools / script_name
        assert script.is_file(), f"Missing tool script: {script}"
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [get_python_exe(), str(script), *args],
            cwd=str(cwd or self.root),
            env=env,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def load_config(self) -> dict[str, Any]:
        assert self.config_path.is_file(), f"Missing config.yaml at {self.config_path}"
        data = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict), f"config.yaml did not parse to dict: {type(data)}"
        return data


@pytest.fixture
def isolated_avgrs_workspace(tmp_path: Path) -> IsolatedWorkspace:
    """Create an isolated copy of avgrs_workspace/ inside tmp_path.

    Never mutates real avgrs_workspace/{state,worktrees,workspace}/.
    """
    assert AVGRS_WORKSPACE.is_dir(), (
        f"Missing required directory {AVGRS_WORKSPACE}; M1 scaffolding has not landed."
    )
    tmp_ws = tmp_path / "avgrs_workspace"
    tmp_ws.mkdir(parents=True, exist_ok=True)

    for subdir in ("tools", "workspace", ".agents", ".devcontainer"):
        src = AVGRS_WORKSPACE / subdir
        assert src.is_dir(), f"Missing required avgrs_workspace subdirectory: {src}"
        shutil.copytree(src, tmp_ws / subdir, symlinks=True)

    (tmp_ws / "worktrees").mkdir(parents=True, exist_ok=True)
    for state_sub in (
        "queue/pending",
        "queue/done",
        "artifacts/experiments",
        "artifacts/literature",
        "reports",
    ):
        (tmp_ws / "state" / state_sub).mkdir(parents=True, exist_ok=True)

    config_path = tmp_ws / "tools" / "config.yaml"
    if config_path.is_file():
        cfg_text = config_path.read_text(encoding="utf-8")
        cfg_text = cfg_text.replace(str(AVGRS_WORKSPACE), str(tmp_ws))
        config_path.write_text(cfg_text, encoding="utf-8")

    # Bootstrap inner git repo inside isolated workspace via tools/init_workspace.sh
    git_dir = tmp_ws / "workspace" / ".git"
    if not git_dir.exists():
        init_script = tmp_ws / "tools" / "init_workspace.sh"
        assert init_script.is_file(), f"Missing workspace bootstrap script at {init_script}"
        init_proc = subprocess.run(
            ["bash", str(init_script), str(tmp_ws / "workspace")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert init_proc.returncode == 0, (
            f"init_workspace.sh failed:\nSTDOUT:\n{init_proc.stdout}\nSTDERR:\n{init_proc.stderr}"
        )
    assert git_dir.exists(), f"Missing inner git repository at {git_dir}"

    env = dict(os.environ)
    py_bin = str(Path(get_python_exe()).parent)
    env["PATH"] = f"{py_bin}:{env.get('PATH', '')}"
    env["AVGRS_WORKSPACE"] = str(tmp_ws)
    env["AVGRS_WORKSPACE_DIR"] = str(tmp_ws)
    env["AVGRS_CONFIG"] = str(config_path)
    env["GIT_AUTHOR_NAME"] = "AVGRS Test"
    env["GIT_AUTHOR_EMAIL"] = "avgrs-test@example.local"
    env["GIT_COMMITTER_NAME"] = "AVGRS Test"
    env["GIT_COMMITTER_EMAIL"] = "avgrs-test@example.local"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    return IsolatedWorkspace(
        root=tmp_ws,
        tools=tmp_ws / "tools",
        workspace=tmp_ws / "workspace",
        worktrees=tmp_ws / "worktrees",
        state=tmp_ws / "state",
        db_path=tmp_ws / "state" / "state.db",
        config_path=config_path,
        env=env,
    )
