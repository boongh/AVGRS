"""Tier 1 benchmark: Split-MNIST (5 sequential tasks, 2 classes per task)."""

from __future__ import annotations

from pathlib import Path

import torch
from torch.utils.data import DataLoader, Subset

from hidden_benchmark.tiers import (
    TaskData,
    TierBenchmark,
    build_synthetic_split_tasks,
    make_task_spec,
)


def _load_local_split_mnist(data_dir: Path, batch_size: int) -> list[TaskData]:
    from torchvision import datasets, transforms

    tfm = transforms.Compose([transforms.ToTensor(), transforms.Normalize((0.1307,), (0.3081,))])
    train_ds = datasets.MNIST(root=str(data_dir), train=True, download=False, transform=tfm)
    eval_ds = datasets.MNIST(root=str(data_dir), train=False, download=False, transform=tfm)

    train_targets = torch.as_tensor(train_ds.targets)
    eval_targets = torch.as_tensor(eval_ds.targets)

    tasks: list[TaskData] = []
    for task_id in range(5):
        c0, c1 = task_id * 2, task_id * 2 + 1
        tr_idx = torch.where((train_targets == c0) | (train_targets == c1))[0].tolist()
        ev_idx = torch.where((eval_targets == c0) | (eval_targets == c1))[0].tolist()
        tasks.append(
            TaskData(
                task_id=task_id,
                class_ids=(c0, c1),
                train_loader=DataLoader(Subset(train_ds, tr_idx), batch_size=batch_size, shuffle=True),
                eval_loader=DataLoader(Subset(eval_ds, ev_idx), batch_size=batch_size, shuffle=False),
            )
        )
    return tasks


def load_tier(
    device: str = "cpu",
    synthetic: bool = True,
    offline: bool = True,
    batch_size: int = 32,
    data_dir: str | Path | None = None,
) -> TierBenchmark:
    """Build Tier 1 Split-MNIST continual-learning benchmark."""
    spec = make_task_spec(
        input_shape=(1, 28, 28),
        num_classes=10,
        num_tasks=5,
        device=device,
    )

    tasks: list[TaskData] | None = None
    if not synthetic and data_dir is not None:
        try:
            tasks = _load_local_split_mnist(Path(data_dir), batch_size=batch_size)
        except (RuntimeError, FileNotFoundError, OSError):
            if not offline:
                raise

    if tasks is None:
        tasks = build_synthetic_split_tasks(
            input_shape=(1, 28, 28),
            num_classes=10,
            num_tasks=5,
            samples_per_class_train=24,
            samples_per_class_eval=12,
            batch_size=batch_size,
            seed=1001,
            noise_std=0.35,
        )

    return TierBenchmark(
        name="tier_1_split_mnist",
        tier_id=1,
        spec=spec,
        tasks=tasks,
        pass_threshold=0.55 if not synthetic else 0.20,
        epochs_per_task=2 if not synthetic else 1,
        task_agnostic_eval=False,
        timeout_sec=120.0,
    )
