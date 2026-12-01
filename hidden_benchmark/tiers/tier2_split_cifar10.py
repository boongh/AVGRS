"""Tier 2 benchmark: Split-CIFAR-10 (5 sequential tasks, 2 classes per task)."""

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


def _load_local_split_cifar10(data_dir: Path, batch_size: int) -> list[TaskData]:
    from torchvision import datasets, transforms

    tfm = transforms.Compose(
        [
            transforms.ToTensor(),
            transforms.Normalize((0.4914, 0.4822, 0.4465), (0.2470, 0.2435, 0.2616)),
        ]
    )
    train_ds = datasets.CIFAR10(root=str(data_dir), train=True, download=False, transform=tfm)
    eval_ds = datasets.CIFAR10(root=str(data_dir), train=False, download=False, transform=tfm)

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
    """Build Tier 2 Split-CIFAR-10 continual-learning benchmark."""
    spec = make_task_spec(
        input_shape=(3, 32, 32),
        num_classes=10,
        num_tasks=5,
        device=device,
    )

    tasks: list[TaskData] | None = None
    if not synthetic and data_dir is not None:
        try:
            tasks = _load_local_split_cifar10(Path(data_dir), batch_size=batch_size)
        except (RuntimeError, FileNotFoundError, OSError):
            if not offline:
                raise

    if tasks is None:
        tasks = build_synthetic_split_tasks(
            input_shape=(3, 32, 32),
            num_classes=10,
            num_tasks=5,
            samples_per_class_train=20,
            samples_per_class_eval=10,
            batch_size=batch_size,
            seed=2002,
            noise_std=0.45,
        )

    return TierBenchmark(
        name="tier_2_split_cifar10",
        tier_id=2,
        spec=spec,
        tasks=tasks,
        pass_threshold=0.45 if not synthetic else 0.15,
        epochs_per_task=3 if not synthetic else 1,
        task_agnostic_eval=False,
        timeout_sec=300.0,
    )
