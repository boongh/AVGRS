"""E2E Tier 1/2 tests: repository layout, Dev Container isolation, .agents/ contracts,
inner git repo, baseline interface/candidate/smoke_test, and ruff cleanliness.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import torch
import yaml
from conftest import (
    AVGRS_WORKSPACE,
    HIDDEN_BENCHMARK,
    PROJECT_ROOT,
    VENV_DIR,
    VENV_PYTEST,
    VENV_PYTHON,
    VENV_RUFF,
    VISUALS_DIR,
    get_python_exe,
    get_ruff_cmd,
    import_module_from_path,
    load_jsonc,
)


def _walk_strings(obj: Any) -> list[str]:
    """Recursively collect all string values from nested JSON objects."""
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_walk_strings(item))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found.append(str(k))
            found.extend(_walk_strings(v))
    return found


def _find_forbidden_keys(obj: Any, path: str = "$") -> list[str]:
    """Recursively locate forbidden GPU keys anywhere in devcontainer.json."""
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            cur = f"{path}.{k}"
            if str(k).lower() in {"gpu", "gpus"}:
                hits.append(f"{cur}={v!r}")
            hits.extend(_find_forbidden_keys(v, cur))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(_find_forbidden_keys(item, f"{path}[{idx}]"))
    return hits


def _is_scoped_avgrs_source(src: str) -> bool:
    if not src:
        return False
    if ".." in Path(src).parts or "/.." in src or "../" in src or src == "..":
        return False
    lower = src.lower()
    if "hidden_benchmark" in lower or "docker.sock" in lower:
        return False
    ws_str = str(AVGRS_WORKSPACE)
    ws_res = str(AVGRS_WORKSPACE.resolve())
    for root in ("${localWorkspaceFolder}", ws_str, ws_res):
        if src == root or src.startswith(f"{root}/"):
            return True
    return False


def _validate_devcontainer_mount(entry: Any, kind: str) -> None:
    if isinstance(entry, dict):
        mtype = str(entry.get("type") or "bind").strip().lower()
        src = str(entry.get("source") or entry.get("src") or "").strip()
        full_str = json.dumps(entry)
    else:
        full_str = str(entry).strip()
        mtype = "bind"
        src = ""
        if "=" in full_str:
            kv: dict[str, str] = {}
            for part in full_str.split(","):
                part = part.strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    kv[k.strip().lower()] = v.strip()
            mtype = kv.get("type", "bind").lower()
            src = kv.get("source") or kv.get("src") or ""
        elif ":" in full_str:
            src = full_str.split(":", 1)[0].strip()

    lower_full = full_str.lower()
    assert "hidden_benchmark" not in lower_full, f"Forbidden mount in {kind}: {entry!r}"
    assert "docker.sock" not in lower_full, f"Forbidden docker.sock mount in {kind}: {entry!r}"
    assert ".." not in full_str, f"Mount escapes via '..' in {kind}: {entry!r}"

    if mtype in {"tmpfs", "volume"} and not src.startswith("/"):
        return

    assert _is_scoped_avgrs_source(src), (
        f"{kind} source={src!r} must stay strictly within ${{localWorkspaceFolder}} or "
        f"{AVGRS_WORKSPACE}: {entry!r}"
    )


def test_venv_and_gitignore_invariants() -> None:
    gitignore = PROJECT_ROOT / ".gitignore"
    assert gitignore.is_file(), f"Missing root .gitignore at {gitignore}"
    gi_text = gitignore.read_text(encoding="utf-8")
    assert ".venv" in gi_text, ".gitignore must ignore .venv"

    git_check = subprocess.run(
        ["git", "-C", str(PROJECT_ROOT), "check-ignore", "-q", ".venv"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert git_check.returncode == 0, "Root git repo must ignore .venv/"

    assert VENV_DIR.is_dir(), f"Missing Python 3.12 virtual environment at {VENV_DIR}"
    assert VENV_PYTHON.is_file(), f"Missing venv python at {VENV_PYTHON}"
    assert VENV_PYTEST.is_file(), f"Missing venv pytest at {VENV_PYTEST}"
    assert VENV_RUFF.is_file(), f"Missing venv ruff at {VENV_RUFF}"

    ver = subprocess.run(
        [
            str(VENV_PYTHON),
            "-c",
            (
                "import sys, torch, torchvision, pytest, yaml; "
                "assert sys.version_info[:2] == (3, 12), sys.version; "
                "print(sys.version.split()[0])"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver.returncode == 0, f".venv Python 3.12 dependency check failed:\n{ver.stderr}"


def test_avgrs_workspace_directory_tree_complete() -> None:
    assert AVGRS_WORKSPACE.is_dir(), f"Missing {AVGRS_WORKSPACE}"

    expected_dirs = [
        ".devcontainer",
        ".agents",
        ".agents/agents",
        ".agents/workflows",
        ".agents/rules",
        ".agents/skills/avgrs-db",
        ".agents/skills/avgrs-worktree",
        "workspace",
        "workspace/src",
        "workspace/tests",
        "worktrees",
        "tools",
        "state",
        "state/queue",
        "state/queue/pending",
        "state/queue/done",
        "state/artifacts",
        "state/artifacts/experiments",
        "state/artifacts/literature",
        "state/reports",
    ]
    missing_dirs = [d for d in expected_dirs if not (AVGRS_WORKSPACE / d).is_dir()]
    assert not missing_dirs, f"Missing avgrs_workspace directories: {missing_dirs}"

    expected_files = [
        ".devcontainer/devcontainer.json",
        ".devcontainer/Dockerfile",
        ".agents/hooks.json",
        ".agents/rules/interface-lock.md",
        ".agents/agents/orchestrator.md",
        ".agents/agents/researcher.md",
        ".agents/agents/worker.md",
        ".agents/agents/verifier.md",
        ".agents/agents/synthesizer.md",
        ".agents/workflows/run-research-batch.md",
        ".agents/workflows/status-report.md",
        ".agents/skills/avgrs-db/SKILL.md",
        ".agents/skills/avgrs-worktree/SKILL.md",
        "workspace/src/interface.py",
        "workspace/src/candidate.py",
        "workspace/tests/smoke_test.py",
        "tools/config.yaml",
        "tools/init_workspace.sh",
        "tools/db_cli.py",
        "tools/worktree_cli.py",
        "tools/pre_tool_guard.py",
        "tools/stop_hook.py",
        "tools/submit_benchmark.py",
        "tools/report.py",
    ]
    missing_files = [f for f in expected_files if not (AVGRS_WORKSPACE / f).is_file()]
    assert not missing_files, f"Missing avgrs_workspace files: {missing_files}"


def test_hidden_benchmark_and_visuals_layout_complete() -> None:
    assert HIDDEN_BENCHMARK.is_dir(), f"Missing {HIDDEN_BENCHMARK}"
    expected_hb = [
        "Dockerfile.gpu",
        "daemon.py",
        "runner.py",
        "guardrails.py",
        "metrics.py",
        "tiers/__init__.py",
        "tiers/tier1_split_mnist.py",
        "tiers/tier2_split_cifar10.py",
        "tiers/tier3_hard_cl.py",
    ]
    missing_hb = [f for f in expected_hb if not (HIDDEN_BENCHMARK / f).is_file()]
    assert not missing_hb, f"Missing hidden_benchmark files: {missing_hb}"

    assert VISUALS_DIR.is_dir(), f"Missing {VISUALS_DIR}"
    expected_visuals = [
        "explainer_isolation_architecture.html",
        "explainer_research_loop.html",
        "larp_neural_terminal.html",
        "larp_radar_pipeline.html",
    ]
    missing_vis = [f for f in expected_visuals if not (VISUALS_DIR / f).is_file()]
    assert not missing_vis, f"Missing visuals HTML files: {missing_vis}"


def test_inner_workspace_git_repo_isolation(tmp_path: Path) -> None:
    ws_src = AVGRS_WORKSPACE / "workspace"
    init_script = AVGRS_WORKSPACE / "tools" / "init_workspace.sh"
    assert init_script.is_file(), f"Missing bootstrap script {init_script}"
    assert os.access(init_script, os.X_OK), f"Bootstrap script must be executable: {init_script}"
    assert not (ws_src / ".git").exists(), (
        "avgrs_workspace/workspace/.git should not exist in root repo; "
        "track files directly and bootstrap via tools/init_workspace.sh"
    )

    ws_dir = tmp_path / "workspace"
    shutil.copytree(ws_src, ws_dir)

    boot = subprocess.run(
        ["bash", str(init_script), str(ws_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert boot.returncode == 0, f"init_workspace.sh failed:\n{boot.stdout}\n{boot.stderr}"
    assert (ws_dir / ".git").exists(), f"Missing inner .git inside {ws_dir}"

    # Verify idempotency when invoked a second time
    boot2 = subprocess.run(
        ["bash", str(init_script), str(ws_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert boot2.returncode == 0, f"Second init_workspace.sh run failed:\n{boot2.stderr}"

    toplevel = subprocess.run(
        ["git", "-C", str(ws_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert toplevel.returncode == 0, f"git rev-parse failed: {toplevel.stderr}"
    assert Path(toplevel.stdout.strip()).resolve() == ws_dir.resolve(), (
        f"Inner git toplevel {toplevel.stdout.strip()} must equal {ws_dir.resolve()}, "
        f"not outer {PROJECT_ROOT}"
    )

    log_proc = subprocess.run(
        ["git", "-C", str(ws_dir), "log", "-1", "--oneline"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert log_proc.returncode == 0 and log_proc.stdout.strip(), (
        f"Inner git repo must have an initial commit: {log_proc.stderr}"
    )

    status_proc = subprocess.run(
        ["git", "-C", str(ws_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert status_proc.returncode == 0
    assert status_proc.stdout.strip() == "", (
        f"Inner git repo working tree must be clean; got:\n{status_proc.stdout}"
    )


def test_devcontainer_isolation_invariants() -> None:
    dc_json_path = AVGRS_WORKSPACE / ".devcontainer" / "devcontainer.json"
    dc_docker_path = AVGRS_WORKSPACE / ".devcontainer" / "Dockerfile"
    assert dc_json_path.is_file(), f"Missing {dc_json_path}"
    assert dc_docker_path.is_file(), f"Missing {dc_docker_path}"

    raw_json = dc_json_path.read_text(encoding="utf-8")
    raw_docker = dc_docker_path.read_text(encoding="utf-8")
    data = load_jsonc(dc_json_path)
    assert isinstance(data, dict), "devcontainer.json must parse to a JSON object"

    combined_lower = (raw_json + "\n" + raw_docker).lower()
    forbidden_tokens = [
        "docker.sock",
        "hidden_benchmark",
        "--gpus",
        "nvidia",
        "devicerequests",
        "--privileged",
    ]
    for token in forbidden_tokens:
        assert token not in combined_lower, (
            f"Dev Container isolation violation: forbidden token {token!r} found in .devcontainer/"
        )

    assert not data.get("privileged", False), "devcontainer.json must not set privileged=true"

    gpu_key_hits = _find_forbidden_keys(data)
    assert not gpu_key_hits, (
        f"devcontainer.json must not declare GPU keys (e.g. hostRequirements.gpu): {gpu_key_hits}"
    )

    all_strings = _walk_strings(data)
    run_args = data.get("runArgs", [])
    if isinstance(run_args, list):
        for arg in run_args:
            assert "gpus" not in str(arg).lower(), f"Forbidden GPU flag in runArgs: {arg}"
            assert "docker.sock" not in str(arg).lower(), f"Forbidden docker.sock in runArgs: {arg}"

    if "mounts" in data:
        mounts = data["mounts"]
        assert isinstance(mounts, list), f"devcontainer.json 'mounts' must be a list: {mounts!r}"
        for m in mounts:
            _validate_devcontainer_mount(m, "mounts")

    workspace_mount = data.get("workspaceMount")
    if workspace_mount is not None:
        assert str(workspace_mount).strip(), "workspaceMount must not be empty if declared"
        _validate_devcontainer_mount(workspace_mount, "workspaceMount")

    workspace_folder = str(data.get("workspaceFolder", ""))
    if workspace_folder:
        assert "hidden_benchmark" not in workspace_folder
        assert ".." not in workspace_folder

    assert not any("/var/run/docker.sock" in s for s in all_strings), (
        "devcontainer.json must never reference /var/run/docker.sock"
    )


def test_agents_worker_shellless_and_hooks_bindings() -> None:
    agents_dir = AVGRS_WORKSPACE / ".agents"
    worker_md = agents_dir / "agents" / "worker.md"
    assert worker_md.is_file(), f"Missing {worker_md}"

    worker_text = worker_md.read_text(encoding="utf-8")
    fm_match = re.match(r"^---\s*\n(.*?)\n---", worker_text, flags=re.DOTALL)
    assert fm_match is not None, "worker.md must start with YAML frontmatter (--- ... ---)"
    frontmatter = yaml.safe_load(fm_match.group(1))
    assert isinstance(frontmatter, dict), "worker.md YAML frontmatter must be a mapping"

    tools = frontmatter.get("tools")
    assert isinstance(tools, list), f"worker.md frontmatter 'tools' must be a list, got {tools!r}"
    assert set(tools) == {"read_file", "edit_file", "run_command"} and len(tools) == 3, (
        "avgrs-worker must declare tools: [read_file, edit_file, run_command] "
        f"(scoped via pre_tool_guard.py); got {tools!r}"
    )
    assert "pre_tool_guard.py" not in worker_text and "html_fetch.py" not in worker_text

    for rel in (
        "agents/orchestrator.md",
        "agents/researcher.md",
        "agents/verifier.md",
        "agents/synthesizer.md",
        "rules/interface-lock.md",
        "workflows/run-research-batch.md",
        "workflows/status-report.md",
        "skills/avgrs-db/SKILL.md",
        "skills/avgrs-worktree/SKILL.md",
    ):
        p = agents_dir / rel
        assert p.is_file() and len(p.read_text(encoding="utf-8").strip()) > 20, (
            f"Missing or empty .agents file: {p}"
        )

    hooks_path = agents_dir / "hooks.json"
    assert hooks_path.is_file(), f"Missing {hooks_path}"
    hooks_data = load_jsonc(hooks_path)
    assert isinstance(hooks_data, dict), "hooks.json must parse to a JSON object"

    # Support top-level PreToolUse/Stop or nested {"hooks": {"PreToolUse": ..., "Stop": ...}}
    hook_root = hooks_data.get("hooks", hooks_data)
    assert isinstance(hook_root, dict), f"Unexpected hooks.json structure: {hooks_data}"
    assert "PreToolUse" in hook_root, f"PreToolUse missing in hooks.json: {list(hook_root)}"
    assert "Stop" in hook_root, f"Stop missing in hooks.json: {list(hook_root)}"

    pre_strings = " ".join(_walk_strings(hook_root["PreToolUse"]))
    stop_strings = " ".join(_walk_strings(hook_root["Stop"]))
    assert "pre_tool_guard.py" in pre_strings, (
        f"PreToolUse must bind tools/pre_tool_guard.py, got: {hook_root['PreToolUse']}"
    )
    assert "stop_hook.py" in stop_strings, (
        f"Stop must bind tools/stop_hook.py, got: {hook_root['Stop']}"
    )


def test_tools_config_yaml_schema() -> None:
    cfg_path = AVGRS_WORKSPACE / "tools" / "config.yaml"
    assert cfg_path.is_file(), f"Missing {cfg_path}"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert isinstance(cfg, dict)

    required_keys = [
        "workspace_dir",
        "worktrees_dir",
        "state_dir",
        "db_path",
        "queue_pending_dir",
        "queue_done_dir",
        "artifacts_dir",
        "reports_dir",
        "max_worker_attempts",
        "heartbeat_ttl_sec",
        "vram_cap_fraction",
        "min_steps_per_sec",
        "tier_timeout_sec",
        "container_runtime",
        "gpu_image",
    ]
    missing = [k for k in required_keys if k not in cfg]
    assert not missing, f"tools/config.yaml missing keys: {missing}"

    assert cfg["max_worker_attempts"] == 5
    assert 0 < float(cfg["vram_cap_fraction"]) <= 0.80
    assert float(cfg["min_steps_per_sec"]) > 0
    assert int(cfg["heartbeat_ttl_sec"]) > 0
    timeouts = cfg["tier_timeout_sec"]
    assert isinstance(timeouts, dict)
    for tier_key in (1, 2, 3):
        assert tier_key in timeouts or str(tier_key) in timeouts


def test_interface_contract_baseline_candidate_and_smoke_test() -> None:
    ws_dir = AVGRS_WORKSPACE / "workspace"
    iface_path = ws_dir / "src" / "interface.py"
    cand_path = ws_dir / "src" / "candidate.py"
    smoke_path = ws_dir / "tests" / "smoke_test.py"

    iface_mod = import_module_from_path("avgrs_test_interface", iface_path, sys_path_root=ws_dir)
    TaskSpec = iface_mod.TaskSpec
    BaseLearner = iface_mod.BaseLearner

    assert dataclasses.is_dataclass(TaskSpec), "TaskSpec must be a dataclass"
    field_names = tuple(f.name for f in dataclasses.fields(TaskSpec))
    assert field_names == ("input_shape", "num_classes", "num_tasks", "device"), (
        f"Unexpected TaskSpec fields: {field_names}"
    )

    spec = TaskSpec(input_shape=(1, 28, 28), num_classes=10, num_tasks=2, device="cpu")
    try:
        spec.num_classes = 5  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("TaskSpec must be frozen=True")

    assert inspect.isabstract(BaseLearner), "BaseLearner must be an ABC"
    assert getattr(BaseLearner, "__abstractmethods__", set()) == {
        "on_task_start",
        "train_step",
        "predict",
        "on_task_end",
    }

    # Ensure src.interface resolves to the same module when importing candidate.py
    sys.modules["src.interface"] = iface_mod
    cand_mod = import_module_from_path("avgrs_test_candidate", cand_path, sys_path_root=ws_dir)
    learners = [
        obj
        for _, obj in inspect.getmembers(cand_mod, inspect.isclass)
        if issubclass(obj, BaseLearner) and obj is not BaseLearner and not inspect.isabstract(obj)
    ]
    assert learners, f"No concrete BaseLearner subclass found in {cand_path}"

    learner = learners[0](spec=spec, hparams={"lr": 0.01})
    learner.on_task_start(0)
    x = torch.randn(4, 1, 28, 28)
    y = torch.randint(0, 10, (4,))
    loss = learner.train_step(x, y, 0)
    assert isinstance(loss, float) and math.isfinite(loss)
    pred = learner.predict(x, task_id=0)
    assert isinstance(pred, torch.Tensor) and pred.shape == (4, 10)
    pred_agnostic = learner.predict(x, task_id=None)
    assert isinstance(pred_agnostic, torch.Tensor) and pred_agnostic.shape == (4, 10)
    learner.on_task_end(0)

    assert smoke_path.is_file(), f"Missing {smoke_path}"
    smoke_env = dict(os.environ)
    smoke_env["PYTHONPATH"] = str(ws_dir)
    smoke_env["PYTHONDONTWRITEBYTECODE"] = "1"
    smoke_proc = subprocess.run(
        [get_python_exe(), "-m", "pytest", "-q", "-p", "no:cacheprovider", str(smoke_path)],
        cwd=str(ws_dir),
        env=smoke_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert smoke_proc.returncode == 0, (
        f"Baseline smoke_test.py failed:\nSTDOUT:\n{smoke_proc.stdout}\nSTDERR:\n{smoke_proc.stderr}"
    )


def test_ruff_check_across_tools_workspace_hidden_benchmark() -> None:
    targets = [
        AVGRS_WORKSPACE / "tools",
        AVGRS_WORKSPACE / "workspace",
        HIDDEN_BENCHMARK,
    ]
    missing = [str(t) for t in targets if not t.exists()]
    assert not missing, f"Cannot lint missing targets: {missing}"

    proc = subprocess.run(
        [*get_ruff_cmd(), "check", *(str(t) for t in targets)],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"ruff check reported violations:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
