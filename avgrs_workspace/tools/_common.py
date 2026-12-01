"""Shared path, configuration, and tool-resolution helpers for AVGRS tools."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None


class AgentError(RuntimeError):
    """A role failed or returned an invalid response."""


DEFAULT_CONFIG: dict[str, Any] = {
    "workspace_dir": "workspace",
    "worktrees_dir": "worktrees",
    "state_dir": "state",
    "db_path": "state/state.db",
    "queue_pending_dir": "state/queue/pending",
    "queue_done_dir": "state/queue/done",
    "heartbeat_path": "state/queue/.daemon_heartbeat",
    "artifacts_dir": "state/artifacts",
    "experiments_artifacts_dir": "state/artifacts/experiments",
    "literature_artifacts_dir": "state/artifacts/literature",
    "reports_dir": "state/reports",
    "max_worker_attempts": 5,
    "heartbeat_ttl_sec": 120,
    "vram_cap_fraction": 0.80,
    "min_steps_per_sec": 1.0,
    "tier_timeout_sec": {1: 120, 2: 300, 3: 600},
    "container_runtime": "docker",
    "gpu_image": "avgrs-gpu-bench:latest",
    "default_max_tier": 3,
}

PATH_KEYS = (
    "workspace_dir",
    "worktrees_dir",
    "state_dir",
    "db_path",
    "queue_pending_dir",
    "queue_done_dir",
    "heartbeat_path",
    "artifacts_dir",
    "experiments_artifacts_dir",
    "literature_artifacts_dir",
    "reports_dir",
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_workspace_root(workspace: str | Path | None = None) -> Path:
    """Resolve avgrs_workspace root from explicit arg, AVGRS_WORKSPACE, or file location."""
    if workspace is not None and str(workspace).strip():
        return Path(workspace).resolve()
    env_ws = os.environ.get("AVGRS_WORKSPACE", "").strip()
    if env_ws:
        return Path(env_ws).resolve()
    return Path(__file__).resolve().parent.parent


def _parse_yaml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib YAML subset parser used when PyYAML is unavailable."""
    data: dict[str, Any] = {}
    current_map_key: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if raw_line.startswith(" ") and current_map_key is not None and ":" in line:
            k, v = line.strip().split(":", 1)
            k_parsed: Any = int(k) if k.strip().isdigit() else k.strip()
            v_str = v.strip().strip("\"'")
            v_parsed: Any = int(v_str) if v_str.isdigit() else v_str
            if isinstance(data.get(current_map_key), dict):
                data[current_map_key][k_parsed] = v_parsed
            continue
        current_map_key = None
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if not val:
            data[key] = {}
            current_map_key = key
        else:
            val_clean = val.strip("\"'")
            if val_clean.isdigit():
                data[key] = int(val_clean)
            else:
                try:
                    data[key] = float(val_clean)
                except ValueError:
                    data[key] = val_clean
    return data


def load_config(
    workspace_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load config.yaml and resolve relative path keys against workspace_root."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg: dict[str, Any] = {
        k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()
    }

    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path))
    else:
        candidates.append(ws_root / "tools" / "config.yaml")
        candidates.append(Path(__file__).resolve().parent / "config.yaml")

    for candidate in candidates:
        if candidate.is_file():
            raw_text = candidate.read_text(encoding="utf-8")
            loaded = yaml.safe_load(raw_text) if yaml is not None else _parse_yaml_fallback(raw_text)
            if isinstance(loaded, dict):
                cfg.update(loaded)
            break

    resolved_paths: dict[str, Path] = {}
    for key in PATH_KEYS:
        raw_val = Path(str(cfg[key]))
        resolved_paths[key] = raw_val if raw_val.is_absolute() else (ws_root / raw_val)

    cfg["workspace_root"] = ws_root
    cfg["paths"] = resolved_paths
    return cfg


def resolve_path(
    cfg: dict[str, Any],
    key: str,
) -> Path:
    """Return resolved Path for a known config path key."""
    paths = cfg.get("paths", {})
    if key in paths:
        return Path(paths[key])
    ws_root = Path(cfg["workspace_root"])
    raw_val = Path(str(cfg[key]))
    return raw_val if raw_val.is_absolute() else (ws_root / raw_val)


def resolve_python_tool(tool_name: str, workspace_root: Path) -> list[str]:
    """Resolve an executable command list for ruff or pytest across host .venv and container."""
    if importlib.util.find_spec(tool_name) is not None:
        return [sys.executable, "-m", tool_name]

    tool_dir = Path(__file__).resolve().parent
    candidates = [
        Path(sys.executable).parent / tool_name,
        workspace_root.parent / ".venv" / "bin" / tool_name,
        tool_dir.parent.parent / ".venv" / "bin" / tool_name,
        Path("/opt/venv/bin") / tool_name,
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)]

    which_hit = shutil.which(tool_name)
    if which_hit:
        return [which_hit]

    return [sys.executable, "-m", tool_name]


if __name__ == "__main__":
    # Dynamic workflow scripts can use subprocesses but cannot import local modules.
    print(json.dumps(load_config(Path.cwd()), default=str))
