"""Regression coverage for explicit, offline benchmark data selection."""

from __future__ import annotations

import pickle
from pathlib import Path
from types import ModuleType

import pytest

from hidden_benchmark import runner
from hidden_benchmark.tiers import tier1_split_mnist, tier2_split_cifar10, tier3_hard_cl


@pytest.mark.parametrize(
    "tier_module,local_loader",
    [
        (tier1_split_mnist, "_load_local_split_mnist"),
        (tier2_split_cifar10, "_load_local_split_cifar10"),
        (tier3_hard_cl, "_load_local_split_cifar100"),
    ],
)
def test_unreadable_real_data_never_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tier_module: ModuleType,
    local_loader: str,
) -> None:
    def corrupt_dataset(*_args: object, **_kwargs: object) -> None:
        raise OSError("Corrupt dataset")

    monkeypatch.setattr(tier_module, local_loader, corrupt_dataset)
    with pytest.raises(OSError, match="Corrupt dataset"):
        tier_module.load_tier(data_dir=tmp_path)


@pytest.mark.parametrize("synthetic", [False, True])
def test_runner_records_actual_source_and_effective_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, synthetic: bool
) -> None:
    monkeypatch.setattr(runner, "_load_candidate_class", lambda _: lambda **_: None)
    monkeypatch.setattr(tier1_split_mnist, "_load_local_split_mnist", lambda *a, **kw: [])
    monkeypatch.setattr(tier1_split_mnist, "build_synthetic_split_tasks", lambda **_: [])

    telemetry = runner.run_benchmark(
        exp_id="exp_provenance",
        commit_hash="abc1234",
        candidate_path=tmp_path / "candidate.py",
        output_path=tmp_path / "telemetry.json",
        device="cpu",
        synthetic=synthetic,
        data_dir=None if synthetic else tmp_path,
        max_tier=1,
    )

    assert telemetry["status"] == "COMPLETED"
    assert telemetry["benchmark_mode"] == ("synthetic" if synthetic else "real")
    assert telemetry["primary_score"] == (None if synthetic else 0.0)
    tier = telemetry["tiers"]["tier1"]
    assert tier["data_source"] == ("synthetic" if synthetic else "mnist")
    assert tier["pass_threshold"] == (0.20 if synthetic else 0.55)
    assert tier["epochs_per_task"] == (1 if synthetic else 2)
    assert tier["primary_score"] == 0.0


def test_runner_writes_failure_for_unloadable_dataset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def corrupt_dataset(*_args: object, **_kwargs: object) -> None:
        raise pickle.UnpicklingError("Corrupt local dataset")

    monkeypatch.setattr(runner, "_load_candidate_class", lambda _: lambda **_: None)
    monkeypatch.setattr(tier1_split_mnist, "_load_local_split_mnist", corrupt_dataset)

    telemetry = runner.run_benchmark(
        exp_id="exp_corrupt_data",
        commit_hash="abc1234",
        candidate_path=tmp_path / "candidate.py",
        output_path=tmp_path / "telemetry.json",
        device="cpu",
        data_dir=tmp_path,
    )

    assert (tmp_path / "telemetry.json").is_file()
    assert telemetry["status"] == "FAILED"
    assert "Corrupt local dataset" in telemetry["abort_reason"]
    assert telemetry["benchmark_mode"] == "real"
    assert telemetry["tier_reached"] == 0
    assert telemetry["primary_score"] is None
    assert telemetry["tiers"] == {}
