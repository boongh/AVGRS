"""Read the benchmark evidence used to rank experiments and select research parents."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

REAL_SOURCES = {1: "mnist", 2: "cifar10", 3: "cifar100"}


def current_result(directory: Path, telemetry: dict[str, Any]) -> bool:
    """Never fall back to a superseded run, even if its score happens to match."""
    marker = directory / "loader_recovery.json"
    if not marker.exists():
        return True
    try:
        recovery = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    run_id = telemetry.get("run_id")
    if not isinstance(recovery, dict) or not run_id or run_id == recovery.get("original_run_id"):
        return False
    # Failures during import can lack provenance. Keep their diagnostics available
    # for synthesis, but only accept scored results from the corrected loader.
    if telemetry.get("status") in ("FAILED", "ABORTED"):
        return True
    provenance = telemetry.get("provenance")
    version = provenance.get("loader_version") if isinstance(provenance, dict) else None
    return isinstance(version, int) and version >= 2


def load_telemetry(exp: dict[str, Any], workspace: Path, artifacts: Path) -> dict[str, Any]:
    paths = [artifacts / exp["exp_id"] / "telemetry.json"]
    if exp.get("telemetry_path"):
        paths.insert(0, workspace / exp["telemetry_path"])
    for path in dict.fromkeys(paths):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(data, dict) and current_result(artifacts / exp["exp_id"], data):
            return data
    return {}


def _unit_interval(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def tier_composite_score(tier_reached: int, primary_score: float) -> float:
    """Combine tier reached and within-tier primary_score into a monotonic ranking score."""
    return float(tier_reached - 1) + float(primary_score)


def verified_tier_scores(exp: dict[str, Any], telemetry: dict[str, Any]) -> dict[int, float]:
    """Return comparable scores only when the row agrees with its real-data artifact."""
    if (
        exp["status"] != "COMPLETED"
        or telemetry.get("benchmark_mode") != "real"
        or telemetry.get("status") not in ("COMPLETED", "BENCHMARKED")
        or telemetry.get("experiment_id") != exp["exp_id"]
    ):
        return {}
    if exp.get("commit_hash") and telemetry.get("commit_hash") != exp["commit_hash"]:
        return {}

    reached = telemetry.get("tier_reached")
    if type(reached) is not int or reached not in REAL_SOURCES or reached != exp["tier_reached"]:
        return {}
    tiers = telemetry.get("tiers")
    if not isinstance(tiers, dict) or len(tiers) != reached:
        return {}
    scores = {}
    for number in range(1, reached + 1):
        tier = tiers.get(f"tier{number}")
        if not isinstance(tier, dict) or tier.get("data_source") != REAL_SOURCES[number]:
            return {}
        epochs = tier.get("epochs_per_task")
        score = tier.get("primary_score")
        if (
            type(epochs) is not int or epochs < 1
            or not _unit_interval(tier.get("pass_threshold"))
            or not _unit_interval(score)
        ):
            return {}
        scores[number] = float(score)

    # Runner tier metrics are rounded to six decimals. The DB may retain more precision.
    top_score = telemetry.get("primary_score")
    for recorded in (exp["primary_score"], top_score if top_score is not None else scores[reached]):
        if not _unit_interval(recorded) or not math.isclose(recorded, scores[reached], abs_tol=5e-7, rel_tol=0):
            return {}
    composite = telemetry.get("composite_score")
    if composite is not None:
        expected_composite = tier_composite_score(reached, scores[reached])
        if type(composite) not in (int, float) or not math.isclose(
            float(composite), expected_composite, abs_tol=5e-7, rel_tol=0
        ):
            return {}
    return scores
