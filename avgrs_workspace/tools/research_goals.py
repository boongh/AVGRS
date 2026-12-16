"""Read the campaign goal at round boundaries and pin it to each proposal."""

from pathlib import Path
from tempfile import TemporaryDirectory

from ._common import load_config, resolve_path

GUIDANCE = {
    "avgrs-researcher": (
        "Use this goal to design a falsifiable proposal within the assigned slot."
    ),
    "avgrs-worker": (
        "Use this goal to interpret implementation choices. Follow the registered "
        "hypothesis and preserve the benchmark constraints."
    ),
    "avgrs-verifier": (
        "Use this goal as context when checking fidelity to the hypothesis. "
        "Judge implementation readiness independently of expected performance."
    ),
    "avgrs-synthesizer": (
        "Explain what the evidence establishes about this goal, including "
        "limitations and unresolved questions."
    ),
}


def configured_goal(workspace: Path) -> str:
    config = load_config(workspace)
    filename = config.get("goal_file")
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Provide --goal or set goal_file in tools/config.yaml")
    path = resolve_path(config, "goal_file")
    try:
        goal = path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read goal_file {path}: {exc}") from exc
    if not goal:
        raise ValueError(f"Empty goal_file: {path}")
    return goal


def save_goal(directory: Path, goal: str) -> None:
    """Publish a complete snapshot without overwriting an existing experiment."""
    with TemporaryDirectory(dir=directory) as staging:
        source = Path(staging) / "GOAL.md"
        source.write_text(goal + "\n", encoding="utf-8")
        (directory / "GOAL.md").hardlink_to(source)


def experiment_goal(root: Path, exp_id: str) -> str | None:
    """Legacy experiments have no saved goal. Never substitute a later goal."""
    path = root / exp_id / "GOAL.md"
    try:
        if path.parent.resolve().parent != root.resolve() or path.is_symlink():
            raise ValueError("invalid goal snapshot path")
        goal = path.read_text(encoding="utf-8").removesuffix("\n")
        if not goal.strip():
            raise ValueError("empty goal snapshot")
        return goal
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"ARTIFACT_READ_FAILED {path}: {exc}") from exc


def goal_prompt(role: str, goal: str) -> str:
    return f"Research goal: {goal}\n{GUIDANCE[role]}"
