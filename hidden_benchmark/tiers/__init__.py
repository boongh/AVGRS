"""Offline-safe continual learning benchmark tier abstractions and synthetic generators."""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import torch
from torch.utils.data import DataLoader, TensorDataset


@dataclass(frozen=True)
class FallbackTaskSpec:
    """Fallback TaskSpec matching avgrs_workspace/workspace/src/interface.py."""

    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


def make_task_spec(
    input_shape: tuple[int, ...],
    num_classes: int,
    num_tasks: int,
    device: str,
) -> Any:
    """Instantiate TaskSpec from src.interface when loaded, else FallbackTaskSpec."""
    iface_mod = sys.modules.get("src.interface")
    spec_cls = getattr(iface_mod, "TaskSpec", FallbackTaskSpec)
    return spec_cls(
        input_shape=input_shape,
        num_classes=num_classes,
        num_tasks=num_tasks,
        device=device,
    )


@dataclass
class TaskData:
    """Train and evaluation DataLoaders for a single continual-learning task."""

    task_id: int
    class_ids: tuple[int, ...]
    train_loader: DataLoader[tuple[torch.Tensor, torch.Tensor]]
    eval_loader: DataLoader[tuple[torch.Tensor, torch.Tensor]]


@dataclass
class TierBenchmark:
    """Complete specification and task sequence for a benchmark tier."""

    name: str
    tier_id: int
    spec: Any
    tasks: list[TaskData]
    pass_threshold: float
    epochs_per_task: int
    task_agnostic_eval: bool
    timeout_sec: float
    data_source: str


def resolve_data_dir(data_dir: str | Path | None, *, synthetic: bool) -> Path | None:
    """Require an explicit local dataset directory or synthetic mode."""
    if synthetic:
        if data_dir is not None:
            raise ValueError("--synthetic cannot be combined with --data-dir")
        return None

    if data_dir is None:
        raise ValueError("Real benchmark mode requires --data-dir")
    root = Path(data_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Benchmark dataset directory does not exist: {root}")
    return root


def build_synthetic_split_tasks(
    *,
    input_shape: tuple[int, ...],
    num_classes: int,
    num_tasks: int,
    samples_per_class_train: int,
    samples_per_class_eval: int,
    batch_size: int,
    seed: int,
    noise_std: float = 0.35,
) -> list[TaskData]:
    """Deterministically generate learnable offline split-classification tasks."""
    if num_classes % num_tasks != 0:
        raise ValueError(
            f"num_classes ({num_classes}) must be divisible by num_tasks ({num_tasks})."
        )
    classes_per_task = num_classes // num_tasks
    flat_dim = math.prod(input_shape)

    gen = torch.Generator().manual_seed(seed)
    prototypes = torch.randn((num_classes, flat_dim), generator=gen) * 1.25

    tasks: list[TaskData] = []
    for task_id in range(num_tasks):
        start_cls = task_id * classes_per_task
        class_ids = tuple(range(start_cls, start_cls + classes_per_task))

        train_xs: list[torch.Tensor] = []
        train_ys: list[torch.Tensor] = []
        eval_xs: list[torch.Tensor] = []
        eval_ys: list[torch.Tensor] = []

        for cls_id in class_ids:
            proto = prototypes[cls_id]
            tr_noise = torch.randn((samples_per_class_train, flat_dim), generator=gen) * noise_std
            ev_noise = torch.randn((samples_per_class_eval, flat_dim), generator=gen) * noise_std
            train_xs.append((proto + tr_noise).reshape(samples_per_class_train, *input_shape))
            train_ys.append(torch.full((samples_per_class_train,), cls_id, dtype=torch.long))
            eval_xs.append((proto + ev_noise).reshape(samples_per_class_eval, *input_shape))
            eval_ys.append(torch.full((samples_per_class_eval,), cls_id, dtype=torch.long))

        x_train = torch.cat(train_xs, dim=0)
        y_train = torch.cat(train_ys, dim=0)
        perm = torch.randperm(x_train.shape[0], generator=gen)
        x_train = x_train[perm]
        y_train = y_train[perm]

        x_eval = torch.cat(eval_xs, dim=0)
        y_eval = torch.cat(eval_ys, dim=0)

        train_loader = DataLoader(
            TensorDataset(x_train, y_train),
            batch_size=batch_size,
            shuffle=False,
        )
        eval_loader = DataLoader(
            TensorDataset(x_eval, y_eval),
            batch_size=batch_size,
            shuffle=False,
        )
        tasks.append(
            TaskData(
                task_id=task_id,
                class_ids=class_ids,
                train_loader=train_loader,
                eval_loader=eval_loader,
            )
        )
    return tasks
