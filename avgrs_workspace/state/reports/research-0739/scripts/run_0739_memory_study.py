"""AVGRS 0739 memory study. Standalone Colab CLI runner.

colab new -s avgrs --gpu T4
colab drivemount -s avgrs
colab exec -s avgrs -f run_0739_memory_study.py

Repeat exec on mounted Drive to resume. One writer. Only load trusted
checkpoints. Default stages 1 and 2 are the seed-0 screen. Stage 3 uses
a separate learner per byte cap. Stage 4 repeats selected caps on new seeds.
Stage 1 measures post-training compression, never a constrained training run.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import math
import os
import random
import statistics
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn
from torch.utils.data import DataLoader, TensorDataset
from torchvision import datasets

QUICK_SMOKE_TEST = False
RUN_QUEUE = True
DRIVE = Path("/content/drive/MyDrive")
DATA_DIR = DRIVE / "avgrs_pick_2026_12_14" / "data"
ROOT = DRIVE / "avgrs_pick_2026_12_16" / "0739_memory_study"
if QUICK_SMOKE_TEST:
    ROOT = ROOT / "smoke_test"
RESULTS = ROOT / "results"
CHECKPOINTS = ROOT / "checkpoints"

SEED = 0
EPOCHS = 2 if QUICK_SMOKE_TEST else 50
TASKS = 3 if QUICK_SMOKE_TEST else 10
CLASSES = 100
CPT = 10
BUDGET = 500
BATCH = 32
MEAN = (0.5071, 0.4867, 0.4408)
STD = (0.2675, 0.2565, 0.2761)
DEVICE = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
AMP = DEVICE.type == "cuda"


STAGES = (1, 2)
SCREEN_SIZES = (2000, 10000)
SCREEN_METHODS = ("derpp", "er_ace", "cls_er")
# Optional comprehensive sweeps. Each (method, seed, budget) trains once.
CAPS_MIB = (48, 64, 96, 144, 192, 256, 512, 896)
CAP_METHODS = ("exp_0739", "derpp", "er_ace", "cls_er", "balanced_er")
CONFIRM_CAPS = (96, 144)
CONFIRM_SEEDS = (1, 2)
TWIN = "exp_0739"
BALANCED = "balanced_er"
CACHE = ROOT / "research_cache"
MIB = 2**20
# Per learner allowance for small non-model state, including RNG and counters.
META = 64 * 1024
VERSION = 1


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write text file via PID-scoped temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: object) -> None:
    """Atomically write JSON file with indent=2."""
    atomic_write_text(path, json.dumps(payload, indent=2))


def set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def atomic_save_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        torch.save(payload, tmp_path)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def compute_single_matrix_metrics(
    accuracy_matrix: list[list[float]],
) -> dict[str, float]:
    """Compute AVGRS acquisition, retention and final accuracy."""
    num_tasks = len(accuracy_matrix)
    final_row = accuracy_matrix[num_tasks - 1]
    avg_acc = float(sum(final_row) / num_tasks)
    diag_mean = float(sum(accuracy_matrix[i][i] for i in range(num_tasks)) / num_tasks)

    if num_tasks <= 1:
        bwt = 0.0
        forgetting = 0.0
    else:
        bwt = float(
            sum(final_row[j] - accuracy_matrix[j][j] for j in range(num_tasks - 1))
            / (num_tasks - 1)
        )
        forget_terms = []
        for j in range(num_tasks - 1):
            peak_prev = max(accuracy_matrix[k][j] for k in range(j, num_tasks - 1))
            forget_terms.append(max(0.0, peak_prev - final_row[j]))
        forgetting = float(sum(forget_terms) / (num_tasks - 1))

    primary_score = float(max(0.0, min(1.0, avg_acc * (1.0 - 0.5 * forgetting))))
    return {
        "avg_acc": avg_acc,
        "bwt": bwt,
        "forgetting": forgetting,
        "primary_score": primary_score,
        "diag_mean": diag_mean,
    }


def compute_cl_metrics_pair(
    accuracy_matrix_cil: list[list[float]],
    accuracy_matrix_til: list[list[float]],
) -> dict[str, float]:
    """Compute fractional metrics for Class-IL and Task-IL."""
    cil = compute_single_matrix_metrics(accuracy_matrix_cil)
    til = compute_single_matrix_metrics(accuracy_matrix_til)
    return {
        "class_il_avg_acc": round(cil["avg_acc"], 6),
        "task_il_avg_acc": round(til["avg_acc"], 6),
        "bwt": round(cil["bwt"], 6),
        "forgetting": round(cil["forgetting"], 6),
        "avgrs_primary_score": round(cil["primary_score"], 6),
        "task_end_diag_mean": round(cil["diag_mean"], 6),
    }


def normalize_batch(
    x: torch.Tensor,
    mean: tuple[float, ...],
    std: tuple[float, ...],
) -> torch.Tensor:
    m = torch.tensor(mean, dtype=x.dtype, device=x.device).view(1, -1, 1, 1)
    s = torch.tensor(std, dtype=x.dtype, device=x.device).view(1, -1, 1, 1)
    return (x - m) / s


def _gather_crop_2d(
    padded: torch.Tensor,
    top: torch.Tensor,
    left: torch.Tensor,
    height: int,
    width: int,
) -> torch.Tensor:
    """Vectorized per-sample crop."""
    b, c, _, w_pad = padded.shape
    device = padded.device
    rows = top[:, None] + torch.arange(height, device=device)[None, :]
    cols = left[:, None] + torch.arange(width, device=device)[None, :]
    row_idx = rows[:, None, :, None].expand(b, c, height, w_pad)
    cropped_h = torch.gather(padded, 2, row_idx)
    col_idx = cols[:, None, None, :].expand(b, c, height, width)
    return torch.gather(cropped_h, 3, col_idx)


def apply_mammoth_train_transform(
    x_raw: torch.Tensor,
    dataset_name: str,
    mean: tuple[float, ...],
    std: tuple[float, ...],
    gen: torch.Generator | None = None,
) -> torch.Tensor:
    """Random crop, horizontal flip and normalization."""
    out = x_raw
    if (
        dataset_name in ("seq-cifar10", "seq-cifar100")
        and out.ndim == 4
        and out.shape[0] > 0
    ):
        b, _, h, w = out.shape
        padded = F.pad(out, (4, 4, 4, 4), mode="constant", value=0.0)
        top_idx = torch.randint(0, 9, (b,), generator=gen, device="cpu").to(
            out.device, non_blocking=True
        )
        left_idx = torch.randint(0, 9, (b,), generator=gen, device="cpu").to(
            out.device, non_blocking=True
        )
        flip_flags = (torch.rand((b,), generator=gen, device="cpu") < 0.5).to(
            out.device, non_blocking=True
        )
        out = _gather_crop_2d(padded, top_idx, left_idx, h, w)
        flip_mask = flip_flags.view(b, 1, 1, 1)
        out = torch.where(flip_mask, torch.flip(out, dims=[-1]), out)
    return normalize_batch(out, mean, std)


def _gn_groups(channels: int, target: int = 8) -> int:
    for g in (target, 8, 4, 2, 1):
        if g > 0 and channels % g == 0:
            return g
    return 1


def _make_norm2d(channels: int, norm_type: str = "bn", gn_groups: int = 8) -> nn.Module:
    if norm_type == "bn":
        return nn.BatchNorm2d(channels)
    if norm_type == "gn":
        return nn.GroupNorm(_gn_groups(channels, gn_groups), channels)
    raise ValueError(f"Unsupported norm_type: {norm_type!r}")


# --- Notebook 00 Baselines Backbones ---
class MammothBasicBlock(nn.Module):
    expansion = 1

    def __init__(
        self,
        in_planes: int,
        planes: int,
        stride: int = 1,
        norm_type: str = "bn",
        gn_groups: int = 8,
    ) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(
            in_planes, planes, kernel_size=3, stride=stride, padding=1, bias=False
        )
        self.bn1 = _make_norm2d(planes, norm_type, gn_groups)
        self.conv2 = nn.Conv2d(
            planes, planes, kernel_size=3, stride=1, padding=1, bias=False
        )
        self.bn2 = _make_norm2d(planes, norm_type, gn_groups)
        self.shortcut: nn.Module = nn.Sequential()
        if stride != 1 or in_planes != planes:
            self.shortcut = nn.Sequential(
                nn.Conv2d(in_planes, planes, kernel_size=1, stride=stride, bias=False),
                _make_norm2d(planes, norm_type, gn_groups),
            )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = F.relu(self.bn1(self.conv1(x)), inplace=True)
        out = self.bn2(self.conv2(out))
        out = out + self.shortcut(x)
        return F.relu(out, inplace=True)


class MammothCifarResNet18(nn.Module):
    """CIFAR ResNet-18 with a stride-one stem and no max pooling."""

    def __init__(
        self,
        in_channels: int = 3,
        num_classes: int = 10,
        norm_type: str = "bn",
        gn_groups: int = 8,
    ) -> None:
        super().__init__()
        self.in_planes = 64
        self.norm_type = norm_type
        self.gn_groups = gn_groups
        self.conv1 = nn.Conv2d(
            in_channels, 64, kernel_size=3, stride=1, padding=1, bias=False
        )
        self.bn1 = _make_norm2d(64, norm_type, gn_groups)
        self.maxpool = nn.Identity()
        self.layer1 = self._make_layer(64, 2, stride=1)
        self.layer2 = self._make_layer(128, 2, stride=2)
        self.layer3 = self._make_layer(256, 2, stride=2)
        self.layer4 = self._make_layer(512, 2, stride=2)
        self.avgpool = nn.AdaptiveAvgPool2d((1, 1))
        self.fc = nn.Linear(512, num_classes)

    def _make_layer(self, planes: int, num_blocks: int, stride: int) -> nn.Sequential:
        strides = [stride] + [1] * (num_blocks - 1)
        layers = []
        for s in strides:
            layers.append(
                MammothBasicBlock(
                    self.in_planes,
                    planes,
                    stride=s,
                    norm_type=self.norm_type,
                    gn_groups=self.gn_groups,
                )
            )
            self.in_planes = planes * MammothBasicBlock.expansion
        return nn.Sequential(*layers)

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        out = F.relu(self.bn1(self.conv1(x)), inplace=True)
        out = self.maxpool(out)
        out = self.layer1(out)
        out = self.layer2(out)
        out = self.layer3(out)
        out = self.layer4(out)
        out = self.avgpool(out)
        return torch.flatten(out, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.fc(self.forward_features(x))


_INITIAL = (1.0, 1.0, 0.0, 0.0)  # Unit logits, zero task-age corrections.


def fit_calibration(
    features: torch.Tensor,
    labels: torch.Tensor,
    prior: tuple[float, ...] = _INITIAL,
    offset: torch.Tensor | None = None,
) -> torch.Tensor:
    # The regularized objective is convex. Its exact Hessian is the
    # probability-weighted feature covariance plus the quadratic penalty.
    initial = torch.tensor(prior, dtype=torch.float64)
    if not len(labels):
        return initial.float()
    features = features.detach().cpu().double()
    labels = labels.cpu().long()
    counts = torch.bincount(labels, minlength=features.shape[1]).double()
    weights = counts[labels].reciprocal()
    weights /= weights.sum()
    offset = 0.0 if offset is None else offset.detach().cpu().double()
    truth = features[torch.arange(len(labels)), labels]
    theta = initial.clone()
    identity = torch.eye(len(initial), dtype=torch.float64)

    def objective(coefficients: torch.Tensor) -> torch.Tensor:
        scores = features @ coefficients + offset
        nll = torch.logsumexp(scores, dim=1) - truth @ coefficients
        return weights @ nll + 0.01 * (coefficients - initial).square().sum()

    for _ in range(20):
        probabilities = (features @ theta + offset).softmax(dim=1)
        mean = (probabilities.unsqueeze(-1) * features).sum(dim=1)
        gradient = weights @ (mean - truth) + 0.02 * (theta - initial)
        if float(gradient.abs().max()) < 1e-7:
            break
        centered = features - mean.unsqueeze(1)
        weighted = centered * (weights[:, None] * probabilities).sqrt().unsqueeze(-1)
        flat = weighted.reshape(-1, len(initial))
        hessian = flat.T @ flat + 0.02 * identity
        direction = torch.linalg.solve(hessian, gradient)
        old = objective(theta)
        descent = gradient @ direction
        step = 1.0
        for _ in range(16):
            proposal = theta - step * direction
            if objective(proposal) <= old - 1e-4 * step * descent:
                theta = proposal
                break
            step *= 0.5
        else:
            break
    if len(prior) == 1 and prior[0] == 1.0:
        theta.clamp_(min=1e-6)  # positive inverse temperature
    return theta.float()


Split = tuple[torch.Tensor, torch.Tensor]
Models = list[MammothCifarResNet18]
Record = dict[str, Any]


def load_split(train: bool) -> list[Split]:
    data = datasets.CIFAR100(root=str(DATA_DIR), train=train, download=True)
    labels = torch.tensor(data.targets)
    images = torch.from_numpy(data.data).permute(0, 3, 1, 2)
    generator = torch.Generator().manual_seed(SEED)
    splits = []
    for task in range(TASKS):
        rows = []
        for label in range(task * CPT, (task + 1) * CPT):
            idx = torch.where(labels == label)[0]
            if QUICK_SMOKE_TEST:
                idx = idx[
                    torch.randperm(len(idx), generator=generator)[: 12 if train else 4]
                ]
            rows.append(idx)
        idx = torch.cat(rows)
        splits.append((images[idx].contiguous(), labels[idx]))
    return splits


def partition(labels: torch.Tensor, task: int, unique: torch.Tensor) -> torch.Tensor:
    # The owner is fixed across every epoch. -1 means shared live data.
    # Each bank alone sees ~10% of each class and only archives that subset.
    owner = torch.full_like(labels, -1)
    rng = torch.Generator().manual_seed(SEED + 1009 + task)
    for label in labels.unique():
        idx = torch.where(labels == label)[0]
        idx = idx[torch.randperm(len(idx), generator=rng)]
        count = max(2, len(idx) // 10)
        idx = idx[unique[idx]]
        if len(idx) < 2 * count:
            raise ValueError("Too few unique examples for disjoint calibration")
        owner[idx[:count]] = 0
        owner[idx[count : 2 * count]] = 1
    return owner


def update_archive(
    previous: Split | None,
    images: torch.Tensor,
    labels: torch.Tensor,
    task: int,
    bank: int,
    banks: int,
    budget: int,
) -> Split:
    # Equal class quotas; assign odd slots from opposite ends across banks.
    capacity = min(budget // banks, (task + 1) * CPT * 500)
    classes = (task + 1) * CPT
    quota, extra = divmod(capacity, classes)
    generator = torch.Generator().manual_seed(SEED + 3000 + task)
    selected = []
    for label in range(classes):
        # Interleave class priorities across tasks to avoid correlating
        # the extra slots with recency in either bank.
        rank = (label % CPT) * (task + 1) + label // CPT
        if bank == 1:
            rank = classes - rank - 1
        count = quota + int(rank < extra)
        if label < task * CPT:
            examples = previous[0][previous[1] == label]
        else:
            examples = images[labels == label]
            examples = examples[torch.randperm(len(examples), generator=generator)]
        selected.append(examples[:count])
    x = torch.cat(selected)
    y = torch.repeat_interleave(
        torch.arange(classes), torch.tensor([len(t) for t in selected])
    )
    if (not QUICK_SMOKE_TEST and len(y) != capacity) or len(y.unique()) != classes:
        raise RuntimeError("Invalid replay allocation")
    return x, y


def augment(x: torch.Tensor, generator: torch.Generator) -> torch.Tensor:
    return apply_mammoth_train_transform(x, "seq-cifar100", MEAN, STD, generator)


def train_epoch(
    models: Models,
    optimizers: list[torch.optim.SGD],
    scalers: list[torch.amp.GradScaler],
    loader: DataLoader,
    archives: list[Split | None],
    generators: list[torch.Generator],
) -> None:
    for model in models:
        model.train()
    for x, y, owner in loader:
        for bank, (model, optimizer, scaler, generator) in enumerate(
            zip(models, optimizers, scalers, generators, strict=True)
        ):
            live = owner != (1 - bank) if len(models) == 2 else owner == -1
            if not live.any():
                continue
            inputs, targets = x[live], y[live]
            if archives[bank] is not None:
                old_x, old_y = archives[bank]
                idx = torch.randperm(len(old_y), generator=generator)[
                    : BATCH // len(models)
                ]
                inputs = torch.cat((inputs, old_x[idx]))
                targets = torch.cat((targets, old_y[idx]))
            inputs = inputs.to(DEVICE).float().div_(255)
            targets = targets.to(DEVICE)
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast(device_type=DEVICE.type, enabled=AMP):
                loss = F.cross_entropy(
                    model(augment(inputs, generator)).float(), targets
                )
            if not torch.isfinite(loss):
                raise FloatingPointError("Nonfinite training loss")
            scaler.scale(loss).backward()
            scaler.step(optimizer)
            scaler.update()


def calibration_features(logits: torch.Tensor, task: int) -> torch.Tensor:
    # One persistent head per bank replaces the sequence of frozen specialists.
    # With the fixed coefficients, within + membership recovers the raw softmax.
    groups = logits[:, : (task + 1) * CPT].reshape(len(logits), task + 1, CPT)
    center = groups.logsumexp(2, keepdim=True) - math.log(CPT)
    overall = center.logsumexp(1, keepdim=True) - math.log(task + 1)
    age = (task - torch.arange(task + 1, device=logits.device)).view(1, -1, 1)
    return torch.stack(
        (
            groups - center,
            (center - overall).expand_as(groups),
            (age / max(task, 1)).expand_as(groups),
            (age == 0).float().expand_as(groups),
        ),
        dim=-1,
    ).flatten(1, 2)


def normalized(images: torch.Tensor) -> torch.Tensor:
    return normalize_batch(images.to(DEVICE).float().div_(255), MEAN, STD)


HISTORY_INITIAL = (1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0)


def unique_masks(train: list[Split]) -> list[torch.Tensor]:
    # Benchmark split preparation only. Use unlabeled raw training pixels,
    # never the test set. Keep all duplicate groups shared and ineligible
    # for replay or calibration. Unique rows retain their seeded order.
    from collections import Counter

    keys = [
        [hashlib.sha256(x.numpy().tobytes()).digest() for x in images]
        for images, _ in train
    ]
    counts = Counter(key for task in keys for key in task)
    return [torch.tensor([counts[key] == 1 for key in task]) for task in keys]


# Adapted from the archived December 9 baseline notebook.
class ReservoirBuffer:
    """Algorithm R reservoir with uint8 pixels and optional FP32 logits."""

    def __init__(
        self,
        capacity: int,
        sample_shape: tuple[int, ...],
        num_classes: int,
        store_logits: bool = False,
        seed: int = 0,
    ) -> None:
        self.capacity = int(capacity)
        self.store_logits = bool(store_logits)
        self.rng = random.Random(seed)
        self.num_seen = 0
        self.num_stored = 0
        self.examples = torch.zeros((self.capacity, *sample_shape), dtype=torch.uint8)
        self.labels = torch.zeros((self.capacity,), dtype=torch.long)
        self.logits = (
            torch.zeros((self.capacity, num_classes), dtype=torch.float32)
            if self.store_logits
            else None
        )

    def __len__(self) -> int:
        return self.num_stored

    def add_data(
        self,
        examples: torch.Tensor,
        labels: torch.Tensor,
        logits: torch.Tensor | None = None,
    ) -> None:
        if self.capacity <= 0:
            return
        ex_cpu = examples.detach().cpu()
        lb_cpu = labels.detach().to("cpu", dtype=torch.long)
        lg_cpu = (
            logits.detach().to("cpu", dtype=torch.float32)
            if (self.store_logits and logits is not None)
            else None
        )

        for i in range(ex_cpu.shape[0]):
            if self.num_stored < self.capacity:
                slot = self.num_stored
                self.num_stored += 1
            else:
                slot = self.rng.randint(0, self.num_seen)
            self.num_seen += 1
            if slot < self.capacity:
                self.examples[slot].copy_(ex_cpu[i])
                self.labels[slot] = lb_cpu[i]
                if self.logits is not None and lg_cpu is not None:
                    self.logits[slot].copy_(lg_cpu[i])

    def get_data(
        self,
        size: int,
        device: torch.device,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        n = min(int(size), self.num_stored)
        idx = torch.tensor(self.rng.sample(range(self.num_stored), n), dtype=torch.long)
        bx = self.examples[idx].to(device, non_blocking=True).float().div_(255)
        by = self.labels[idx].to(device, non_blocking=True)
        bl = (
            self.logits[idx].to(device, non_blocking=True)
            if self.logits is not None
            else None
        )
        return bx, by, bl

    def state_dict(self) -> dict[str, Any]:
        return {
            "num_seen": self.num_seen,
            "num_stored": self.num_stored,
            "examples": self.examples[: self.num_stored].clone(),
            "labels": self.labels[: self.num_stored].clone(),
            "logits": self.logits[: self.num_stored].clone()
            if self.logits is not None
            else None,
            "rng_state": self.rng.getstate(),
        }

    def load_state_dict(self, state: dict[str, Any]) -> None:
        self.num_seen = int(state["num_seen"])
        self.num_stored = int(state["num_stored"])
        if self.num_stored > 0:
            self.examples[: self.num_stored].copy_(state["examples"])
            self.labels[: self.num_stored].copy_(state["labels"])
            if self.logits is not None and state["logits"] is not None:
                self.logits[: self.num_stored].copy_(state["logits"])
        self.rng.setstate(state["rng_state"])


def update_ema_model(
    ema_model: nn.Module, working_model: nn.Module, alpha: float
) -> None:
    with torch.no_grad():
        for p_ema, p_w in zip(
            ema_model.parameters(), working_model.parameters(), strict=True
        ):
            p_ema.data.mul_(alpha).add_(p_w.data, alpha=1.0 - alpha)
        for b_ema, b_w in zip(
            ema_model.buffers(), working_model.buffers(), strict=True
        ):
            if b_ema.dtype.is_floating_point:
                b_ema.data.mul_(alpha).add_(b_w.data, alpha=1.0 - alpha)
            else:
                b_ema.data.copy_(b_w.data)


class BaselineCLRunner:
    """Unified implementation of Mammoth ER, DER++, ER-ACE, and CLS-ER."""

    def __init__(
        self,
        method: str,
        model: nn.Module,
        dataset_name: str,
        spec: dict[str, Any],
        preset: dict[str, Any],
        buffer_size: int,
        device: torch.device,
        seed: int = 0,
        use_amp: bool = False,
    ) -> None:
        self.method = method.lower()
        self.model = model.to(device)
        self.dataset_name = dataset_name
        self.spec = spec
        self.preset = preset
        self.device = device
        self.use_amp = bool(use_amp and device.type == "cuda")
        self.scaler = torch.amp.GradScaler("cuda", enabled=self.use_amp)

        sample_shape = (spec["in_channels"], spec["image_size"], spec["image_size"])
        self.buffer = ReservoirBuffer(
            capacity=buffer_size,
            sample_shape=sample_shape,
            num_classes=spec["num_classes"],
            store_logits=(self.method == "derpp"),
            seed=seed + 11,
        )
        self.aug_gen = torch.Generator(device="cpu")
        self.aug_gen.manual_seed(seed + 23)
        self.ema_rng = random.Random(seed + 37)

        self.plastic_model: nn.Module | None = None
        self.stable_model: nn.Module | None = None
        if self.method == "cls_er":
            self.plastic_model = copy.deepcopy(self.model).to(device)
            self.stable_model = copy.deepcopy(self.model).to(device)
            for t in (self.plastic_model, self.stable_model):
                t.eval()
                for p in t.parameters():
                    p.requires_grad_(False)

        self.seen_classes = torch.zeros(
            (spec["num_classes"],), dtype=torch.bool, device=device
        )
        self.optimizer = self._make_optimizer()

    def _make_optimizer(self) -> torch.optim.SGD:
        return torch.optim.SGD(
            self.model.parameters(),
            lr=float(self.preset["lr"]),
            momentum=float(self.preset["momentum"]),
            weight_decay=float(self.preset["weight_decay"]),
        )

    def get_eval_model(self) -> nn.Module:
        if self.method == "cls_er" and self.stable_model is not None:
            return self.stable_model
        return self.model

    def observe_batch(self, x_raw: torch.Tensor, y: torch.Tensor) -> float:
        x_raw_dev = x_raw.to(self.device, dtype=torch.float32, non_blocking=True).div_(
            255
        )
        y_dev = y.to(self.device, dtype=torch.long, non_blocking=True)
        mean, std = self.spec["mean"], self.spec["std"]

        present = torch.unique(y_dev, sorted=True)
        self.seen_classes[present] = True

        self.model.train()
        self.optimizer.zero_grad(set_to_none=True)

        x_cur = apply_mammoth_train_transform(
            x_raw_dev, self.dataset_name, mean, std, self.aug_gen
        )
        has_past = len(self.buffer) > 0
        mbs = int(self.preset["replay_batch_size"])

        with torch.amp.autocast("cuda", enabled=self.use_amp):
            if self.method == "er":
                if has_past:
                    bx, by, _ = self.buffer.get_data(mbs, self.device)
                    bx_aug = apply_mammoth_train_transform(
                        bx, self.dataset_name, mean, std, self.aug_gen
                    )
                    logits = self.model(torch.cat([x_cur, bx_aug], dim=0))
                    loss = F.cross_entropy(logits, torch.cat([y_dev, by], dim=0))
                else:
                    logits = self.model(x_cur)
                    loss = F.cross_entropy(logits, y_dev)
                store_logits = None

            elif self.method == "derpp":
                logits_cur = self.model(x_cur)
                loss = F.cross_entropy(logits_cur, y_dev)
                if has_past:
                    bx1, _, bl1 = self.buffer.get_data(mbs, self.device)
                    bx1_aug = apply_mammoth_train_transform(
                        bx1, self.dataset_name, mean, std, self.aug_gen
                    )
                    loss = loss + float(self.preset["alpha"]) * F.mse_loss(
                        self.model(bx1_aug), bl1
                    )

                    bx2, by2, _ = self.buffer.get_data(mbs, self.device)
                    bx2_aug = apply_mammoth_train_transform(
                        bx2, self.dataset_name, mean, std, self.aug_gen
                    )
                    loss = loss + float(self.preset["beta"]) * F.cross_entropy(
                        self.model(bx2_aug), by2
                    )
                store_logits = logits_cur.detach()

            elif self.method == "er_ace":
                logits_cur = self.model(x_cur)
                cur_idx = present
                y_cur_local = torch.searchsorted(cur_idx, y_dev)
                loss = F.cross_entropy(logits_cur[:, cur_idx], y_cur_local)
                if has_past:
                    bx, by, _ = self.buffer.get_data(mbs, self.device)
                    bx_aug = apply_mammoth_train_transform(
                        bx, self.dataset_name, mean, std, self.aug_gen
                    )
                    logits_rep = self.model(bx_aug)
                    seen_idx = torch.nonzero(self.seen_classes, as_tuple=False).squeeze(
                        1
                    )
                    y_rep_local = torch.searchsorted(seen_idx, by)
                    loss = loss + F.cross_entropy(logits_rep[:, seen_idx], y_rep_local)
                store_logits = None

            elif self.method == "cls_er":
                assert self.plastic_model is not None and self.stable_model is not None
                if has_past:
                    bx, by, _ = self.buffer.get_data(mbs, self.device)
                    bx_aug = apply_mammoth_train_transform(
                        bx, self.dataset_name, mean, std, self.aug_gen
                    )
                    logits_all = self.model(torch.cat([x_cur, bx_aug], dim=0))
                    n_cur = x_cur.shape[0]
                    logits_rep = logits_all[n_cur:]
                    loss_ce = F.cross_entropy(logits_all, torch.cat([y_dev, by], dim=0))

                    with torch.no_grad():
                        logits_p = self.plastic_model(bx_aug)
                        logits_s = self.stable_model(bx_aug)
                        prob_p = (
                            F.softmax(logits_p, dim=-1)
                            .gather(1, by.unsqueeze(1))
                            .squeeze(1)
                        )
                        prob_s = (
                            F.softmax(logits_s, dim=-1)
                            .gather(1, by.unsqueeze(1))
                            .squeeze(1)
                        )
                        target_logits = torch.where(
                            (prob_p > prob_s).unsqueeze(1), logits_p, logits_s
                        )

                    loss = loss_ce + float(self.preset["lambda_cls"]) * F.mse_loss(
                        logits_rep, target_logits
                    )
                else:
                    logits_cur = self.model(x_cur)
                    loss = F.cross_entropy(logits_cur, y_dev)
                store_logits = None
            else:
                raise ValueError(f"Unsupported method: {self.method}")

        if not torch.isfinite(loss):
            raise FloatingPointError("Nonfinite baseline loss")
        self.scaler.scale(loss).backward()
        self.scaler.step(self.optimizer)
        self.scaler.update()

        if self.method == "cls_er":
            assert self.plastic_model is not None and self.stable_model is not None
            if self.ema_rng.random() < float(self.preset["r_p"]):
                update_ema_model(
                    self.plastic_model, self.model, float(self.preset["alpha_p"])
                )
            if self.ema_rng.random() < float(self.preset["r_s"]):
                update_ema_model(
                    self.stable_model, self.model, float(self.preset["alpha_s"])
                )

        self.buffer.add_data(x_raw, y_dev, logits=store_logits)
        return float(loss.detach().item())


# Persistent storage is measured at task boundaries, including the model
# that will initialize the next task. Working memory is measured separately.
def nbytes(obj: object) -> int:
    if isinstance(obj, torch.Tensor):
        return obj.numel() * obj.element_size()
    if isinstance(obj, dict):
        return sum(nbytes(v) for v in obj.values())
    if isinstance(obj, (tuple, list)):
        return sum(nbytes(v) for v in obj)
    return 0


def pack(weights: Record, precision: str) -> Record:
    packed = {}
    for key, w in weights.items():
        w = w.detach().cpu()
        if precision == "int8" and w.ndim >= 2 and w.is_floating_point():
            scale = w.flatten(1).abs().amax(1).clamp_min(1e-12) / 127
            shape = (-1,) + (1,) * (w.ndim - 1)
            packed[key] = (
                (w / scale.view(shape)).round().clamp(-127, 127).to(torch.int8),
                scale,
            )
        elif precision == "fp16" and w.is_floating_point():
            packed[key] = w.half()
        elif precision in ("fp32", "fp16", "int8"):
            packed[key] = w.clone()
        else:
            raise ValueError(precision)
    return packed


def unpack(packed: Record) -> Record:
    out = {}
    for key, value in packed.items():
        if isinstance(value, tuple):
            q, scale = value
            out[key] = q.float() * scale.view((-1,) + (1,) * (q.ndim - 1))
        else:
            out[key] = value.float() if value.is_floating_point() else value
    return out


def retained(task: int, k: int) -> list[int]:
    # Reserve k-1 fixed checkpoints and one rolling latest. This can only
    # discard a past model. It never recovers previously evicted weights.
    anchors = [round(j * (TASKS - 1) / (k - 1)) for j in range(k - 1)]
    return [j for j in anchors if j < task] + [task]


def storage(models: int, replay: int, heads: int = 0) -> Record:
    return dict(
        model_bytes=models,
        replay_bytes=replay,
        calibration_bytes=heads,
        metadata_reserve_bytes=META,
        total_bytes=models + replay + heads + META,
    )


def preset(method: str) -> Record:
    # Freeze M500 settings so that increasing capacity changes one factor.
    opts = dict(
        lr=0.03 if method in ("derpp", "er_ace") else 0.1,
        momentum=0.0,
        weight_decay=0.0,
        replay_batch_size=BATCH,
        milestones=[1] if QUICK_SMOKE_TEST else [35, 45],
    )
    if method == "derpp":
        opts.update(alpha=0.1, beta=0.5)
    if method == "cls_er":
        opts.update(lambda_cls=0.15, alpha_p=0.999, alpha_s=0.999, r_p=0.7, r_s=0.1)
    return opts


def policies(k: int, precision: str, screen: bool) -> dict[str, tuple[int, str]]:
    if not screen:
        return {f"k{k}_{precision}": (k, precision)}
    return {
        f"k{n}_{p}": (n, p)
        for p, counts in (
            ("fp32", (1, 2, 3, 5, 10)),
            ("fp16", (10,)),
            ("int8", (2, 5, 10)),
        )
        for n in sorted({min(TASKS, c) for c in counts})
    }


def plan() -> tuple[list[Record], list[Record]]:
    base = MammothCifarResNet18(num_classes=CLASSES).state_dict()
    sizes = {p: nbytes(pack(base, p)) for p in ("fp32", "fp16", "int8")}
    jobs = {}
    grid = []

    def add(method: str, seed: int, cap: int = 0, slots: int = 500) -> None:
        if method not in (TWIN, BALANCED, "derpp", "er_ace", "cls_er"):
            raise ValueError(method)
        budget = cap * MIB
        screen = method == TWIN and not cap
        k, p = 1, "fp32"
        copies = 3 if method == "cls_er" else 1
        if method == TWIN:
            slots = BUDGET
            if screen:
                k = TASKS
            else:
                # Maximize history, prefer higher precision on ties.
                options = [
                    (n, quality, prec)
                    for quality, prec in enumerate(("int8", "fp16", "fp32"))
                    for n in range(1, TASKS + 1)
                    if storage(2 * n * sizes[prec], slots * 3080, 56)["total_bytes"]
                    <= budget
                ]
                if not options:
                    grid.append(
                        dict(method=method, seed=seed, cap_mib=cap, status="infeasible")
                    )
                    return
                k, _, p = max(options)
            variants = policies(k, p, screen)
            maximum = storage(2 * k * sizes[p], slots * 3080, 56 if k > 1 else 32)
        else:
            cost = 3480 if method == "derpp" else 3080
            if cap:
                slots = min(50000, (budget - META - copies * sizes[p]) // cost)
            if slots < CLASSES:
                grid.append(
                    dict(method=method, seed=seed, cap_mib=cap, status="infeasible")
                )
                return
            if slots > 50000:
                raise ValueError("Replay size above CIFAR-100 train count")
            variants = {"full": (1, p)}
            maximum = storage(copies * sizes[p], slots * cost)
        label = "screen" if screen else (f"k{k}_{p}" if method == TWIN else f"M{slots}")
        key = f"{method}_{label}_seed{seed}"
        # A saturated policy can satisfy multiple upper bounds.
        grid.append(
            dict(
                method=method,
                seed=seed,
                cap_mib=cap or None,
                status="scheduled",
                job=key,
                planned_bytes=maximum["total_bytes"],
                buffer_size=slots,
            )
        )
        jobs[key] = dict(
            key=key,
            version=VERSION,
            method=method,
            seed=seed,
            buffer_size=slots,
            screen=screen,
            variants={name: list(v) for name, v in variants.items()},
            planned_bytes=maximum["total_bytes"],
            dataset="seq-cifar100",
            backbone="resnet18_bn",
            epochs_per_task=EPOCHS,
            tasks=TASKS,
            batch_size=BATCH,
            preset=preset(method),
            smoke=QUICK_SMOKE_TEST,
        )

    if not set(STAGES).issubset({1, 2, 3, 4}) or not STAGES:
        raise ValueError(STAGES)
    if 1 in STAGES:
        add(TWIN, 0)
    if 2 in STAGES:
        for slots in SCREEN_SIZES:
            for method in SCREEN_METHODS:
                add(method, 0, slots=slots)
    for stage, seeds, caps in ((3, (0,), CAPS_MIB), (4, CONFIRM_SEEDS, CONFIRM_CAPS)):
        if stage in STAGES:
            for seed in seeds:
                for cap in sorted(caps):
                    if cap <= 0:
                        raise ValueError(cap)
                    for method in CAP_METHODS:
                        add(method, seed, cap)
    return list(jobs.values()), grid


def sparse_features(series: dict[int, torch.Tensor], task: int) -> torch.Tensor:
    # Use the first retained snapshot containing each class as its proxy
    # birth module. Mean subsequent evidence uses only later retained models.
    out = series[task].new_zeros(len(series[task]), (task + 1) * CPT, 7)
    previous = -1
    for j, logits in series.items():
        blocks = logits[:, : (j + 1) * CPT].reshape(len(logits), j + 1, CPT)
        centers = blocks.logsumexp(2, keepdim=True) - math.log(CPT)
        global_center = blocks.flatten(1).logsumexp(1).view(-1, 1, 1) - math.log(
            (j + 1) * CPT
        )
        uv = torch.stack(
            (blocks - centers, (centers - global_center).expand_as(blocks)), dim=-1
        ).flatten(1, 2)
        start = (previous + 1) * CPT
        end = (j + 1) * CPT
        out[:, start:end, :2] = uv[:, start:end]
        if start:
            out[:, :start, 2:4] += uv[:, :start]
        if j == task:
            out[:, :, 4] = (blocks - global_center).flatten(1)
            out[:, start:end, 6] = 1.0
        previous = j
    for pos, j in enumerate(series):
        lo = (list(series)[pos - 1] + 1) * CPT if pos else 0
        out[:, lo : (j + 1) * CPT, 2:4] /= max(1, len(series) - 1 - pos)
    out[:, :, 5] = (
        (task - torch.arange(task + 1, device=out.device)) / max(1, task)
    ).repeat_interleave(CPT)
    return out


def metrics(probs: torch.Tensor, labels: torch.Tensor, task: int) -> Record:
    if not probs.isfinite().all():
        raise FloatingPointError("Nonfinite predictions")
    y = labels.to(probs.device)
    predicted = probs.argmax(1)
    true_task = y // CPT
    mask = probs.view(len(y), task + 1, CPT)[
        torch.arange(len(y), device=y.device), true_task
    ]
    correct = predicted == y
    identified = predicted // CPT == true_task
    newest = predicted // CPT == task

    def row(hits: torch.Tensor) -> list[float]:
        return [
            (hits[true_task == t].double().mean().item() if t <= task else 0.0)
            for t in range(TASKS)
        ]

    return dict(
        cil=row(correct),
        til=row(mask.argmax(1) == y % CPT),
        task_membership=identified.float().mean().item(),
        conditional_accuracy=correct[identified].float().mean().item()
        if identified.any()
        else None,
        newest_share=newest.float().mean().item(),
        old_to_new=newest[true_task < task].float().mean().item() if task else None,
        test_nll=-probs.gather(1, y[:, None]).clamp_min(1e-30).log().mean().item(),
    )


def logits_for(model: nn.Module, images: torch.Tensor) -> torch.Tensor:
    model.eval()
    return torch.cat([model(normalized(x)) for x in images.split(128)])


def readout(
    data: dict[int, list[Split]],
    archives: list[Split],
    labels: torch.Tensor,
    task: int,
    k: int,
) -> Record:
    ids = retained(task, k)
    pair = []
    heads = []
    for b in range(2):
        features = (
            calibration_features(data[task][b][0], task)
            if k == 1
            else sparse_features({j: data[j][b][0] for j in ids}, task)
        )
        prior = _INITIAL if k == 1 else HISTORY_INITIAL
        theta = fit_calibration(features, archives[1 - b][1], prior)
        heads.append(theta)
        test = (
            calibration_features(data[task][b][1], task)
            if k == 1
            else sparse_features({j: data[j][b][1] for j in ids}, task)
        )
        pair.append((test @ theta.to(DEVICE)).softmax(1))
    result = metrics(torch.stack(pair).mean(0), labels, task)
    result.update(
        coefficients=torch.stack(heads).tolist(),
        retained_tasks=[j + 1 for j in ids],
        forwards_per_image=2 * len(ids),
    )
    return result


def anchor_path(job: Record, t: int) -> Path:
    folder = CACHE if job["screen"] else CHECKPOINTS
    return folder / job["key"] / f"snapshot_{t + 1:02}.pt"


def load_anchor(job: Record, t: int) -> list[Record]:
    saved = torch.load(anchor_path(job, t), map_location="cpu", weights_only=True)
    if saved["task"] != t or saved["config"] != job:
        raise ValueError("Snapshot mismatch")
    return saved["pair"]


@torch.inference_mode()
def evaluate_twins(
    job: Record,
    task: int,
    current: list[Record],
    archives: list[Split],
    images: torch.Tensor,
    labels: torch.Tensor,
) -> dict[str, Record]:
    variants = job["variants"]
    probe = MammothCifarResNet18(num_classes=CLASSES).to(DEVICE)
    rows = {}
    for precision in sorted({v[1] for v in variants.values()}):
        arms = {a: k for a, (k, p) in variants.items() if p == precision}
        needed = sorted({j for k in arms.values() for j in retained(task, k)})
        data = {}
        costs = {}
        for j in needed:
            packed = current if j == task else load_anchor(job, j)
            if job["screen"] and precision != "fp32":
                packed = [pack(w, precision) for w in packed]
            costs[j] = nbytes(packed)
            data[j] = []
            for bank, weights in enumerate(packed):
                probe.load_state_dict(unpack(weights))
                heldout = logits_for(probe, archives[1 - bank][0])
                test = logits_for(probe, images)
                data[j].append((heldout, test))
        if job["screen"] and precision == "fp32":
            # Research only. Training and capped jobs never load this file.
            atomic_save_checkpoint(
                CACHE / job["key"] / f"logits_{task + 1:02}.pt",
                dict(
                    config=job,
                    task=task,
                    logits=data,
                    labels=labels,
                    calibration_labels=[y for _, y in reversed(archives)],
                ),
            )
        for arm, k in arms.items():
            row = readout(data, archives, labels, task, k)
            size = sum(costs[j] for j in retained(task, k))
            row.update(storage(size, nbytes(archives), 8 * len(row["coefficients"][0])))
            rows[arm] = row
    return rows


def model_list(runner: BaselineCLRunner) -> list[nn.Module]:
    if runner.method == "cls_er":
        return [runner.model, runner.plastic_model, runner.stable_model]
    return [runner.model]


def make_runner(job: Record) -> BaselineCLRunner:
    return BaselineCLRunner(
        job["method"],
        MammothCifarResNet18(num_classes=CLASSES),
        job["dataset"],
        dict(in_channels=3, image_size=32, num_classes=CLASSES, mean=MEAN, std=STD),
        job["preset"],
        job["buffer_size"],
        DEVICE,
        job["seed"],
        AMP,
    )


def verify_size(job: Record, rows: Record) -> None:
    for arm, row in rows.items():
        if row["total_bytes"] > job["planned_bytes"]:
            raise RuntimeError(f"Storage limit exceeded for {arm}")


def run(job: Record, train: list[Split], tests: list[Split]) -> Record:
    global SEED
    SEED = job["seed"]
    set_seed(SEED)
    if AMP:
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
    key = job["key"]
    path = CHECKPOINTS / f"{key}.pt"
    method = job["method"]
    twin = method == TWIN
    banks = 2 if twin else 1
    runner = None
    if method in (TWIN, BALANCED):
        models = [
            MammothCifarResNet18(num_classes=CLASSES).to(DEVICE) for _ in range(banks)
        ]
        scalers = [torch.amp.GradScaler("cuda", enabled=AMP) for _ in models]
        generators = [
            torch.Generator().manual_seed(SEED + 23 + b) for b in range(banks)
        ]
        optimizers = [
            torch.optim.SGD(m.parameters(), lr=job["preset"]["lr"]) for m in models
        ]
    else:
        runner = make_runner(job)
        models = model_list(runner)
        scalers = [runner.scaler]
        optimizers = [runner.optimizer]
        generators = [runner.aug_gen]
    state = dict(
        config=job,
        amp=AMP,
        history=[],
        epoch=0,
        seconds=0.0,
        peak_mb=0.0,
        archives=[None] * banks,
        devices=[],
    )
    if path.exists():
        state = torch.load(path, map_location="cpu", weights_only=False)
        if state["config"] != job or state["amp"] != AMP:
            raise ValueError(f"Incompatible checkpoint {path}")
        for m, w in zip(models, state.pop("weights"), strict=True):
            m.load_state_dict(unpack(w))
        for scaler, x in zip(scalers, state.pop("scalers"), strict=True):
            scaler.load_state_dict(x)
        for gen, x in zip(generators, state.pop("generators"), strict=True):
            gen.set_state(x)
        if runner:
            runner.buffer.load_state_dict(state.pop("buffer"))
            runner.seen_classes.copy_(state.pop("seen"))
            runner.ema_rng.setstate(state.pop("ema_rng"))
        print(
            "Restored",
            key,
            "tasks",
            len(state["history"]),
            "epochs",
            state["epoch"],
            flush=True,
        )
    device = torch.cuda.get_device_name() if AMP else "cpu"
    if device not in state["devices"]:
        state["devices"].append(device)
    base_seconds = state["seconds"]
    started = time.monotonic()

    def save(packed: list[Record] | None = None) -> None:
        # Zero-momentum SGD has no optimizer tensors. LR follows the epoch.
        if AMP:
            torch.cuda.synchronize()
            state["peak_mb"] = max(
                state["peak_mb"], torch.cuda.max_memory_allocated() / MIB
            )
        extra = {}
        if runner:
            extra.update(
                buffer=runner.buffer.state_dict(),
                seen=runner.seen_classes.cpu(),
                ema_rng=runner.ema_rng.getstate(),
            )
        state["seconds"] = base_seconds + time.monotonic() - started
        atomic_save_checkpoint(
            path,
            dict(
                **state,
                **extra,
                weights=packed
                if packed is not None
                else [m.state_dict() for m in models],
                scalers=[s.state_dict() for s in scalers],
                generators=[g.get_state() for g in generators],
            ),
        )

    masks = unique_masks(train) if twin else None
    for task in range(len(state["history"]), TASKS):
        x, y = train[task]
        owner = partition(y, task, masks[task]) if twin else torch.full_like(y, -1)
        if twin and ((owner != -1) & ~masks[task]).any():
            raise RuntimeError("Non-unique calibration record")
        shuffle = torch.Generator().manual_seed(SEED * 100 + task)
        if state["epoch"]:
            shuffle.set_state(state["shuffle"])
        loader = DataLoader(
            TensorDataset(x, y, owner),
            batch_size=BATCH,
            generator=shuffle,
            shuffle=True,
            pin_memory=AMP,
        )
        for epoch in range(state["epoch"], EPOCHS):
            lr = job["preset"]["lr"] * 0.1 ** sum(
                epoch >= v for v in job["preset"]["milestones"]
            )
            for opt in optimizers:
                opt.param_groups[0]["lr"] = lr
            if runner:
                for bx, by, _ in loader:
                    runner.observe_batch(bx, by)
            else:
                train_epoch(
                    models, optimizers, scalers, loader, state["archives"], generators
                )
            state.update(epoch=epoch + 1, shuffle=shuffle.get_state())
            save()
            if (epoch + 1) % 5 == 0:
                print(key, "task", task + 1, "epoch", epoch + 1, flush=True)
        if not runner:
            for b in range(banks):
                keep = owner == b if twin else owner == -1
                state["archives"][b] = update_archive(
                    state["archives"][b],
                    x[keep],
                    y[keep],
                    task,
                    b,
                    banks,
                    job["buffer_size"],
                )
        images, labels = [torch.cat(z) for z in zip(*tests[: task + 1], strict=True)]
        boundary = None
        if twin:
            k, precision = next(iter(job["variants"].values()))
            if job["screen"]:
                k, precision = TASKS, "fp32"
            boundary = [pack(m.state_dict(), precision) for m in models]
            if job["screen"] or task in retained(TASKS - 1, k)[:-1]:
                record = dict(config=job, task=task, pair=boundary)
                if job["screen"]:
                    record["archives"] = state["archives"]
                atomic_save_checkpoint(anchor_path(job, task), record)
            rows = evaluate_twins(
                job, task, boundary, state["archives"], images, labels
            )
            for row in rows.values():
                row.update(
                    duplicate_rows_shared=int((~masks[task]).sum()),
                    archive_sizes=[len(y) for _, y in state["archives"]],
                )
            # In capped runs, quantization error propagates to the next task
            # even without interruption. No access to pre-compression copies.
            for m, w in zip(models, boundary, strict=True):
                m.load_state_dict(unpack(w))
        else:
            with torch.inference_mode():
                model = runner.get_eval_model() if runner else models[0]
                probs = logits_for(model, images)[:, : (task + 1) * CPT].softmax(1)
                row = metrics(probs, labels, task)
            if runner:
                buf = runner.buffer
                replay = nbytes([buf.examples, buf.labels, buf.logits])
                count = len(buf)
            else:
                replay = nbytes(state["archives"])
                count = len(state["archives"][0][1])
            row.update(storage(sum(nbytes(m.state_dict()) for m in models), replay))
            row.update(forwards_per_image=1, archive_sizes=[count])
            rows = {"full": row}
        # Training visits each row 50 times. Report distinct retained
        # pixels so repeated reservoir draws are visible at large M.
        retained_images = (
            [runner.buffer.examples[: len(runner.buffer)]]
            if runner
            else [a[0] for a in state["archives"]]
        )
        unique_count = len(
            {
                hashlib.sha256(image.tobytes()).digest()
                for batch in retained_images
                for image in batch.numpy()
            }
        )
        for row in rows.values():
            row["unique_replay_images"] = unique_count
        verify_size(job, rows)
        state["history"].append(rows)
        state["epoch"] = 0
        save(boundary)
        print(
            key,
            "task",
            task + 1,
            {a: round(100 * sum(r["cil"]) / (task + 1), 2) for a, r in rows.items()},
            flush=True,
        )
    state["seconds"] = base_seconds + time.monotonic() - started
    return state


def result_path(job: Record, arm: str) -> Path:
    return RESULTS / f"{job['key']}_{arm}_seq-cifar100_resnet18_bn_ep{EPOCHS}.json"


def publish(job: Record, state: Record) -> None:
    for arm in job["variants"]:
        rows = [r[arm] for r in state["history"]]
        cil = [r["cil"] for r in rows]
        til = [r["til"] for r in rows]
        record = dict(
            config=job,
            method=job["method"],
            ablation_mode=arm,
            seed=job["seed"],
            timing_group=job["key"],
            accuracy_matrix_cil=cil,
            accuracy_matrix_til=til,
            **compute_cl_metrics_pair(cil, til),
            evaluation=rows,
            wall_clock_sec=state["seconds"],
            peak_vram_mb=state["peak_mb"],
            devices=state["devices"],
            amp=state["amp"],
            mode="offline_compression_screen" if job["screen"] else "boundary_storage",
            max_persistent_bytes=max(row["total_bytes"] for row in rows),
        )
        atomic_write_json(result_path(job, arm), record)


def read_group(job: Record) -> list[Record]:
    found = []
    for arm in job["variants"]:
        path = result_path(job, arm)
        if not path.exists():
            return []
        try:
            r = json.loads(path.read_text())
            if r["config"] != job:
                raise RuntimeError(
                    f"Different configuration in {path}. Use a new output folder."
                )
            if r["ablation_mode"] != arm or len(r["evaluation"]) != TASKS:
                return []
            for key in ("cil", "til"):
                matrix = r["accuracy_matrix_" + key]
                if matrix != [row[key] for row in r["evaluation"]]:
                    return []
                if any(
                    len(row) != TASKS or not all(0 <= x <= 1 for x in row)
                    for row in matrix
                ):
                    return []
            stats = compute_cl_metrics_pair(
                r["accuracy_matrix_cil"], r["accuracy_matrix_til"]
            )
            if any(r[k] != v for k, v in stats.items()):
                return []
            for row in r["evaluation"]:
                if row["total_bytes"] != sum(
                    row[k]
                    for k in (
                        "model_bytes",
                        "replay_bytes",
                        "calibration_bytes",
                        "metadata_reserve_bytes",
                    )
                ):
                    return []
            peak = max(row["total_bytes"] for row in r["evaluation"])
            if peak != r["max_persistent_bytes"] or peak > job["planned_bytes"]:
                return []
            if r["wall_clock_sec"] <= 0:
                return []
            found.append(r)
        except (KeyError, ValueError, TypeError):
            return []
    return found


def write_table(name: str, rows: list[Record], fields: str) -> None:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields.split())
    writer.writeheader()
    writer.writerows(rows)
    atomic_write_text(RESULTS / name, out.getvalue())


def report(jobs: list[Record], grid: list[Record], status: Record) -> None:
    times = []
    table = []
    for job in jobs:
        key = job["key"]
        records = read_group(job)
        if not records:
            continue
        caps = [
            entry["cap_mib"]
            for entry in grid
            if entry.get("job") == key and entry["cap_mib"]
        ]
        first = records[0]
        times.append(
            dict(
                training_group=key,
                readouts=len(records),
                seconds=first["wall_clock_sec"],
                minutes=round(first["wall_clock_sec"] / 60, 2),
                device=" / ".join(first["devices"]),
                peak_mb=round(first["peak_vram_mb"], 2),
            )
        )
        for r in records:
            row = r["evaluation"][-1]
            if any(r["max_persistent_bytes"] > cap * MIB for cap in caps):
                raise RuntimeError("Result exceeds cap")
            table.append(
                dict(
                    job=key,
                    seed=job["seed"],
                    method=job["method"],
                    arm=r["ablation_mode"],
                    mode=r["mode"],
                    buffer_size=job["buffer_size"],
                    caps_mib=" ".join(map(str, caps)),
                    peak_mib=round(r["max_persistent_bytes"] / MIB, 4),
                    **{
                        k: row[k]
                        for k in (
                            "model_bytes",
                            "replay_bytes",
                            "calibration_bytes",
                            "metadata_reserve_bytes",
                            "forwards_per_image",
                            "unique_replay_images",
                            "old_to_new",
                            "test_nll",
                        )
                    },
                    cil=r["class_il_avg_acc"],
                    til=r["task_il_avg_acc"],
                    forgetting=r["forgetting"],
                    old=sum(row["cil"][:-1]) / (TASKS - 1),
                    latest=row["cil"][-1],
                )
            )
    write_table(
        "experiment_times.csv",
        times,
        "training_group readouts seconds minutes device peak_mb",
    )
    write_table(
        "summary_table.csv",
        table,
        "job seed method arm mode buffer_size caps_mib peak_mib "
        "model_bytes replay_bytes calibration_bytes metadata_reserve_bytes "
        "forwards_per_image unique_replay_images "
        "cil til forgetting old latest old_to_new test_nll",
    )
    # Match methods by seed and cap. An uncapped offline screen must
    # never enter this table, even if its estimated bytes happen to fit.
    paired = []
    for cap in sorted({e["cap_mib"] for e in grid if e["cap_mib"]}):
        cohort = {
            (r["method"], r["seed"]): r
            for r in table
            if str(cap) in r["caps_mib"].split() and r["mode"] == "boundary_storage"
        }
        for method in sorted({m for m, _ in cohort if m != TWIN}):
            seeds = sorted(
                seed for m, seed in cohort if m == method and (TWIN, seed) in cohort
            )
            if not seeds:
                continue
            diffs = [
                100 * (cohort[TWIN, i]["cil"] - cohort[method, i]["cil"]) for i in seeds
            ]
            paired.append(
                dict(
                    cap_mib=cap,
                    baseline=method,
                    seeds=" ".join(map(str, seeds)),
                    n=len(seeds),
                    mean_gap_pp=statistics.mean(diffs),
                    sd_gap_pp=statistics.stdev(diffs) if len(diffs) > 1 else "",
                    gaps_pp=json.dumps(diffs),
                )
            )
    write_table(
        "paired_by_budget.csv",
        paired,
        "cap_mib baseline seeds n mean_gap_pp sd_gap_pp gaps_pp",
    )
    lines = [
        "# 0739 memory study",
        f"Completed {len(times)}/{len(jobs)} training groups.",
        "Screen rows share one FP32 trajectory and estimate compressed storage.",
        "Capped rows restore the stored state at task boundaries. "
        "Peak MiB includes replay and a metadata reserve.",
        "A blank cap denotes a screen or fixed-slot run. "
        "Multiple caps can share a saturated configuration.",
        "",
        "| Job | Arm | Cap MiB | Peak MiB | Class-IL % | Old % | Latest % | "
        "Task-IL % |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in table:
        lines.append(
            f"| {r['job']} | {r['arm']} | {r['caps_mib']} | {r['peak_mib']:.2f} | "
            f"{100 * r['cil']:.2f} | {100 * r['old']:.2f} | {100 * r['latest']:.2f} | "
            f"{100 * r['til']:.2f} |"
        )
    lines += [
        "",
        "Total active minutes including evaluation "
        f"{sum(r['seconds'] for r in times) / 60:.1f}.",
    ]
    if paired:
        lines += ["", "## Paired Class-IL differences by cap", ""]
        for comparison in paired:
            lines.append(
                f"- {comparison['cap_mib']} MiB, 0739 minus "
                f"{comparison['baseline']} {comparison['mean_gap_pp']:+.2f} pp "
                f"over {comparison['n']} paired seed(s)."
            )
    atomic_write_text(RESULTS / "RESULTS_SUMMARY_TO_SHARE.md", "\n".join(lines) + "\n")
    atomic_write_json(RESULTS / "queue_status.json", status)
    atomic_write_json(RESULTS / "study_plan.json", dict(jobs=jobs, comparisons=grid))


def main() -> None:
    if not DRIVE.is_dir():
        raise RuntimeError("Mount Google Drive first")
    if RUN_QUEUE and not QUICK_SMOKE_TEST and not AMP:
        raise RuntimeError("Select a GPU")
    jobs, grid = plan()
    RESULTS.mkdir(exist_ok=True, parents=True)
    # Keep previous stages in the report when enabling another batch.
    registry = ROOT / "registered_jobs.json"
    previous = (
        json.loads(registry.read_text())
        if registry.exists()
        else dict(jobs=[], grid=[])
    )
    known = {j["key"]: j for j in previous["jobs"]}
    for j in jobs:
        if known.setdefault(j["key"], j) != j:
            raise ValueError("Job settings changed. Use a new root.")
    all_jobs = list(known.values())
    all_grid = previous["grid"] + [e for e in grid if e not in previous["grid"]]
    atomic_write_json(registry, dict(jobs=all_jobs, grid=all_grid))
    log = RESULTS / "queue_status.json"
    status = json.loads(log.read_text()) if log.exists() else {}
    for j in all_jobs:
        key = j["key"]
        if read_group(j):
            status[key] = "complete"
        elif key not in status or status[key] in ("complete", "running"):
            status[key] = "pending"
    report(all_jobs, all_grid, status)
    print("Output", ROOT, "selected groups", len(jobs), flush=True)
    if not RUN_QUEUE:
        return
    pending = [j for j in jobs if status[j["key"]] != "complete"]
    if not pending:
        print("All selected groups complete")
        return
    train, tests = load_split(True), load_split(False)
    for job in pending:
        key = job["key"]
        status[key] = "running"
        atomic_write_json(log, status)
        print("Starting", key, flush=True)
        try:
            state = run(job, train, tests)
            publish(job, state)
            del state
            if not read_group(job):
                raise OSError("Result verification failed")
            status[key] = "complete"
            (CHECKPOINTS / f"{key}.pt").unlink(missing_ok=True)
            if not job["screen"] and job["method"] == TWIN:
                for t in range(TASKS):
                    anchor_path(job, t).unlink(missing_ok=True)
        except Exception:
            status[key] = traceback.format_exc()
            print(status[key], flush=True)
        report(all_jobs, all_grid, status)
    if any(status[j["key"]] != "complete" for j in jobs):
        raise RuntimeError(f"Some selected groups failed. Check {log} and rerun.")
    print("Finished", RESULTS, flush=True)


if __name__ == "__main__":
    main()
