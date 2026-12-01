"""Tier 3 benchmark: Hard Class-Incremental Continual Learning (task_id=None at inference)."""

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


def _load_local_split_cifar100(data_dir: Path, batch_size: int) -> list[TaskData]:
    from torchvision import datasets, transforms

    tfm = transforms.Compose(
        [
            transforms.ToTensor(),
            transforms.Normalize((0.5071, 0.4867, 0.4408), (0.2675, 0.2565, 0.2761)),
        ]
    )
    train_ds = datasets.CIFAR100(root=str(data_dir), train=True, download=False, transform=tfm)
    eval_ds = datasets.CIFAR100(root=str(data_dir), train=False, download=False, transform=tfm)

    train_targets = torch.as_tensor(train_ds.targets)
    eval_targets = torch.as_tensor(eval_ds.targets)

    tasks: list[TaskData] = []
    for task_id in range(10):
        class_ids = tuple(range(task_id * 10, (task_id + 1) * 10))
        tr_mask = torch.zeros_like(train_targets, dtype=torch.bool)
        ev_mask = torch.zeros_like(eval_targets, dtype=torch.bool)
        for cls_id in class_ids:
            tr_mask |= train_targets == cls_id
            ev_mask |= eval_targets == cls_id
        tr_idx = torch.where(tr_mask)[0].tolist()
        ev_idx = torch.where(ev_mask)[0].tolist()
        tasks.append(
            TaskData(
                task_id=task_id,
                class_ids=class_ids,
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
    """Build Tier 3 hard class-incremental continual-learning benchmark."""
    tasks: list[TaskData] | None = None
    num_classes = 20
    num_tasks = 5

    if not synthetic and data_dir is not None:
        try:
            tasks = _load_local_split_cifar100(Path(data_dir), batch_size=batch_size)
            num_classes = 100
            num_tasks = 10
        except (RuntimeError, FileNotFoundError, OSError):
            if not offline:
                raise

    spec = make_task_spec(
        input_shape=(3, 32, 32),
        num_classes=num_classes,
        num_tasks=num_tasks,
        device=device,
    )

    if tasks is None:
        tasks = build_synthetic_split_tasks(
            input_shape=(3, 32, 32),
            num_classes=num_classes,
            num_tasks=num_tasks,
            samples_per_class_train=16,
            samples_per_class_eval=8,
            batch_size=batch_size,
            seed=3003,
            noise_std=0.55,
        )

    return TierBenchmark(
        name="tier_3_hard_cl",
        tier_id=3,
        spec=spec,
        tasks=tasks,
        pass_threshold=0.35 if not synthetic else 0.10,
        epochs_per_task=4 if not synthetic else 1,
        task_agnostic_eval=True,
        timeout_sec=600.0,
    )
