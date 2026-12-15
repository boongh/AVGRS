"""AVGRS 0739 • paired CIFAR-100 mechanism study on ResNet-18 BN.

    colab new -s avgrs --gpu T4
    colab drivemount -s avgrs
    colab exec -s avgrs -f run_0739_focus.py

Repeat exec to resume on the same Drive. One writer only. Restore only your
own checkpoints. RUN_QUEUE=False rebuilds summaries without training.
Seed 0 is retrained with duplicate protection, added controls and history.

Source: exp_0739 approved candidate.diff, fca26ee281ce0adb95f6745c0ba5c9eabfeec259.
The original seven features and opposite/own/fixed fits run on frozen FP32
task snapshots. The four-feature transfer uses just the latest two models.
Both share Dec 15 transfer training (stratified unique exclusive records, raw
CIFAR, ordinary CE, fixed global replay). Neither replicates the native
quantized compact cosine modules, log-prior training or per-task byte cap.
"""

from __future__ import annotations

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
ROOT = DRIVE / "avgrs_pick_2026_12_15" / "0739_focus"
if QUICK_SMOKE_TEST:
    ROOT = ROOT / "smoke_test"
RESULTS = ROOT / "results"
CHECKPOINTS = ROOT / "checkpoints"

SEEDS = (0,) if QUICK_SMOKE_TEST else (0, 1, 2)
SEED = SEEDS[0]
EPOCHS = 2 if QUICK_SMOKE_TEST else 50
TASKS = 2 if QUICK_SMOKE_TEST else 10
CLASSES = 100
CPT = 10
BUDGET = 500
BATCH = 32
MEAN = (0.5071, 0.4867, 0.4408)
STD = (0.2675, 0.2565, 0.2761)
DEVICE = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
AMP = DEVICE.type == "cuda"

TWIN = "exp_0739"
ER = "balanced_er"
ARMS = {
    TWIN: (
        "opposite",
        "own",
        "fixed",
        "temperature",
        "newest_bias",
        "task_bias",
        "swapped_fit",
        "shuffled_labels",
        "history_opposite",
        "history_own",
        "history_fixed",
    ),
    ER: ("single",),
}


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
) -> Split:
    # Equal class quotas; assign odd slots from opposite ends across banks.
    capacity = BUDGET // banks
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


def history_features(series: list[torch.Tensor]) -> torch.Tensor:
    # Each element contains one snapshot's logits for the SAME inputs.
    last = len(series) - 1
    out = series[-1].new_zeros(len(series[-1]), (last + 1) * CPT, 7)
    for j, logits in enumerate(series):
        visible = logits[:, : (j + 1) * CPT]
        overall = visible.logsumexp(1, keepdim=True) - math.log(visible.size(1))
        for birth in range(j + 1):
            dest = out[:, birth * CPT : (birth + 1) * CPT]
            group = visible[:, birth * CPT : (birth + 1) * CPT]
            center = group.logsumexp(1, keepdim=True) - math.log(CPT)
            if j == birth:
                dest[:, :, 0] = group - center
                dest[:, :, 1] = center - overall
                dest[:, :, 5] = (last - birth) / max(1, last)
                dest[:, :, 6] = float(birth == last)
            else:
                dest[:, :, 2] += (group - center) / (last - birth)
                dest[:, :, 3] += (center - overall) / (last - birth)
            if j == last:
                dest[:, :, 4] = group - overall
    return out


def features_for(
    bank: Models, inputs: torch.Tensor
) -> tuple[torch.Tensor, torch.Tensor]:
    series = [model(inputs) for model in bank]
    return calibration_features(series[-1], len(bank) - 1), history_features(series)


def fit_bank(
    bank: Models, archives: list[Split], index: int, task: int
) -> dict[str, torch.Tensor]:
    weights = {
        "fixed": torch.tensor(_INITIAL),
        "history_fixed": torch.tensor(HISTORY_INITIAL),
    }
    for name, src in (("own", index), ("opposite", 1 - index)):
        x, y = archives[src]
        chunks = [features_for(bank, normalized(b)) for b in x.split(128)]
        four, seven = [torch.cat(parts).cpu() for parts in zip(*chunks, strict=True)]
        weights[name] = fit_calibration(four, y)
        weights["history_" + name] = fit_calibration(seven, y, HISTORY_INITIAL)
        if name == "opposite":
            # Same held-out images and penalty. Bias-only fits keep all
            # class logits fixed. Offset's true-class term is constant.
            raw = four[:, :, 0] + four[:, :, 1]
            temp = fit_calibration(raw.unsqueeze(-1), y, (1.0,)).item()
            weights["temperature"] = torch.tensor([temp, temp, 0.0, 0.0])
            bias = fit_calibration(four[:, :, 3:], y, (0.0,), raw).item()
            weights["newest_bias"] = torch.tensor([1.0, 1.0, 0.0, bias])
            groups = torch.eye(task + 1).repeat_interleave(CPT, dim=0)
            weights["task_bias"] = fit_calibration(
                groups.expand(len(y), -1, -1), y, (0.0,) * (task + 1), raw
            )
            rng = torch.Generator().manual_seed(SEED + 5000 + task * 2 + index)
            weights["shuffled_labels"] = fit_calibration(
                four, y[torch.randperm(len(y), generator=rng)]
            )
    return weights


def calibrate(
    banks: list[Models], archives: list[Split], task: int
) -> dict[str, torch.Tensor]:
    by_bank = [fit_bank(bank, archives, i, task) for i, bank in enumerate(banks)]
    for i, w in enumerate(by_bank):
        # Only two banks exist, so shuffling archive ownership would just
        # reproduce own. Instead exchange fits AFTER opposite calibration.
        w["swapped_fit"] = by_bank[1 - i]["opposite"]
    return {
        arm: torch.stack([w[arm] for w in by_bank]).to(DEVICE) for arm in ARMS[TWIN]
    }


def predict(
    banks: list[Models], weights: dict[str, torch.Tensor], x: torch.Tensor, task: int
) -> dict[str, torch.Tensor]:
    if len(banks) == 1:
        return {"single": banks[0][-1](x)[:, : (task + 1) * CPT].softmax(1)}
    scores = {}
    for i, bank in enumerate(banks):
        four, seven = features_for(bank, x)
        for arm, pair in weights.items():
            w = pair[i]
            if arm == "task_bias":
                logits = four[:, :, 0] + four[:, :, 1] + w.repeat_interleave(CPT)
            else:
                logits = (seven if arm.startswith("history_") else four) @ w
            scores[arm] = scores.get(arm, 0.0) + 0.5 * logits.softmax(1)
    return scores


@torch.inference_mode()
def evaluate(
    method: str,
    banks: list[Models],
    archives: list[Split],
    task: int,
    tests: list[Split],
) -> tuple[dict[str, Record], Record]:
    for bank in banks:
        bank[-1].eval()
    weights = calibrate(banks, archives, task) if method == TWIN else {}
    diagnostics = dict(
        archive_sizes=[len(y) for _, y in archives],
        coefficients={k: v.tolist() for k, v in weights.items()},
    )
    rows = {arm: dict(cil=[0.0] * TASKS, til=[0.0] * TASKS) for arm in ARMS[method]}
    # Accumulate counts on GPU to avoid per-arm synchronizations.
    counts = torch.zeros(len(rows), task + 1, 5, device=DEVICE, dtype=torch.float64)
    for t, (images, labels) in enumerate(tests[: task + 1]):
        for batch, target in zip(images.split(128), labels.split(128), strict=True):
            y = target.to(DEVICE)
            probs = torch.stack(
                list(predict(banks, weights, normalized(batch), task).values())
            )
            pred = probs.argmax(2)
            masked = probs[:, :, t * CPT : (t + 1) * CPT].argmax(2) + t * CPT
            nll = (
                -probs.gather(2, y.view(1, -1, 1).expand(len(rows), -1, 1))
                .clamp_min(1e-30)
                .log()
            )
            counts[:, t] += torch.stack(
                [
                    (pred == y).sum(1),
                    (masked == y).sum(1),
                    (pred // CPT == task).sum(1),
                    (pred // CPT == t).sum(1),
                    nll.sum((1, 2)),
                ],
                dim=1,
            )
    counts = counts.cpu()
    if not counts.isfinite().all():
        raise FloatingPointError("Invalid evaluation")
    sizes = torch.tensor([len(y) for _, y in tests[: task + 1]])
    total = int(sizes.sum())
    for row, c in zip(rows.values(), counts, strict=True):
        for j, key in enumerate(("cil", "til")):
            row[key][: task + 1] = (c[:, j] / sizes).tolist()
        hits, _, newest, members, nll = c.sum(0).tolist()
        row.update(
            newest_share=newest / total,
            task_membership=members / total,
            conditional_accuracy=hits / members if members else None,
            old_to_new=float(c[:-1, 2].sum() / sizes[:-1].sum()) if task else None,
            test_nll=nll / total,
        )
    return rows, diagnostics


def snapshot_path(task: int) -> Path:
    return CHECKPOINTS / f"banks_seed{SEED}_task{task}.pt"


def frozen_pair(task: int) -> Models:
    saved = torch.load(snapshot_path(task), map_location="cpu", weights_only=True)
    if saved["task"] != task or saved["config"] != protocol(TWIN):
        raise ValueError("Wrong task snapshot")
    pair = []
    for data in saved["weights"]:
        model = MammothCifarResNet18(num_classes=CLASSES)
        model.load_state_dict(data)
        pair.append(model.eval().requires_grad_(False).to(DEVICE))
    return pair


def protocol(method: str) -> Record:
    return dict(
        version=3,
        split_policy="stratified_unique" if method == TWIN else "all",
        method=method,
        dataset="seq-cifar100",
        seed=SEED,
        tasks=TASKS,
        epochs_per_task=EPOCHS,
        backbone="resnet18_bn",
        buffer_size=BUDGET,
        batch_size=BATCH,
        lr=0.1,
        milestones=[1] if QUICK_SMOKE_TEST else [35, 45],
        use_amp=AMP,
        smoke=QUICK_SMOKE_TEST,
    )


def run_group(
    method: str, train: list[Split], tests: list[Split], path: Path
) -> dict[str, Record]:
    set_seed(SEED)
    if AMP:
        torch.cuda.reset_peak_memory_stats()
    config = protocol(method)
    banks = 2 if method == TWIN else 1
    models = [
        MammothCifarResNet18(num_classes=CLASSES).to(DEVICE) for _ in range(banks)
    ]
    generators = [torch.Generator().manual_seed(SEED + 23 + i) for i in range(banks)]
    scalers = [torch.amp.GradScaler("cuda", enabled=AMP) for _ in models]
    state = dict(
        config=config,
        archives=[None] * banks,
        epoch=0,
        history=[],
        diagnostics=[],
        peak_mb=0.0,
        seconds=0.0,
    )
    if path.exists():
        state = torch.load(path, map_location="cpu", weights_only=False)
        if state["config"] != config:
            raise ValueError(f"Incompatible checkpoint: {path}")
        for model, weights in zip(models, state.pop("weights"), strict=True):
            model.load_state_dict(weights)
        for scaler, saved in zip(scalers, state.pop("scalers"), strict=True):
            scaler.load_state_dict(saved)
        for generator, saved in zip(generators, state.pop("augmentation"), strict=True):
            generator.set_state(saved)
        print(
            f"Restored {method}: {len(state['history'])} tasks, {state['epoch']} epochs"
        )
    prior = state["seconds"]
    start = time.monotonic()

    def save() -> None:
        state["seconds"] = prior + time.monotonic() - start
        if AMP:
            state["peak_mb"] = max(
                state["peak_mb"], torch.cuda.max_memory_allocated() / 2**20
            )
        atomic_save_checkpoint(
            path,
            dict(
                **state,
                weights=[model.state_dict() for model in models],
                scalers=[scaler.state_dict() for scaler in scalers],
                augmentation=[generator.get_state() for generator in generators],
            ),
        )

    # Each completed boundary is a separate immutable pair. No quadratic
    # growth of the rolling checkpoint, and resume needs no earlier training.
    past = [[] for _ in models]
    completed = len(state["history"])
    if method == TWIN and completed < TASKS:
        for t in range(completed):
            for bank, model in zip(past, frozen_pair(t), strict=True):
                bank.append(model)
    masks = unique_masks(train) if banks == 2 else None
    for task in range(completed, TASKS):
        images, labels = train[task]
        owner = (
            partition(labels, task, masks[task])
            if banks == 2
            else torch.full_like(labels, -1)
        )
        shuffle = torch.Generator().manual_seed(SEED * 100 + task)
        if state["epoch"]:
            shuffle.set_state(state["shuffle"])
        loader = DataLoader(
            TensorDataset(images, labels, owner),
            batch_size=BATCH,
            generator=shuffle,
            shuffle=True,
            pin_memory=AMP,
        )
        # Plain zero-momentum SGD has no per-parameter state. Reconstruct its
        # exact LR from the completed epoch count, including on resume.
        optimizers = [
            torch.optim.SGD(model.parameters(), lr=config["lr"]) for model in models
        ]
        for epoch in range(state["epoch"], EPOCHS):
            decays = sum(epoch >= milestone for milestone in config["milestones"])
            for optimizer in optimizers:
                optimizer.param_groups[0]["lr"] = config["lr"] * 0.1**decays
            train_epoch(
                models,
                optimizers,
                scalers,
                loader,
                state["archives"],
                generators,
            )
            state["epoch"] = epoch + 1
            state["shuffle"] = shuffle.get_state()
            save()
            if (epoch + 1) % 5 == 0:
                print(
                    f"{method} task {task + 1}/{TASKS}, epoch {epoch + 1}/{EPOCHS}",
                    flush=True,
                )
        for bank in range(banks):
            keep = owner == bank if banks == 2 else owner == -1
            state["archives"][bank] = update_archive(
                state["archives"][bank],
                images[keep],
                labels[keep],
                task,
                bank,
                banks,
            )
        if method == TWIN and task < TASKS - 1:
            atomic_save_checkpoint(
                snapshot_path(task),
                dict(
                    config=config, task=task, weights=[m.state_dict() for m in models]
                ),
            )
        series = [old + [m] for old, m in zip(past, models, strict=True)]
        rows, diagnostics = evaluate(method, series, state["archives"], task, tests)
        if method == TWIN and task < TASKS - 1:
            for bank, model in zip(past, frozen_pair(task), strict=True):
                bank.append(model)
        if banks == 2:
            violations = int(((owner != -1) & ~masks[task]).sum())
            if violations:
                raise RuntimeError("Duplicate admitted to an exclusive bank")
            diagnostics.update(
                exposure_violations=violations,
                duplicate_rows_shared=int((~masks[task]).sum()),
                exclusive_counts=[int((owner == b).sum()) for b in range(2)],
            )
        state["history"].append(rows)
        state["diagnostics"].append(diagnostics)
        state["epoch"] = 0
        save()
        for arm, row in rows.items():
            print(
                f"{method}/{arm} after task {task + 1}: "
                f"{sum(row['cil']) / (task + 1):.2%}",
                flush=True,
            )

    seconds = prior + time.monotonic() - start
    results = {}
    for arm in ARMS[method]:
        rows = [step[arm] for step in state["history"]]
        cil, til = [row["cil"] for row in rows], [row["til"] for row in rows]
        results[arm] = dict(
            **config,
            ablation_mode=arm,
            num_params=sum(p.numel() for m in models for p in m.parameters())
            * (TASKS if arm.startswith("history_") else 1),
            model_state_bytes=sum(
                p.numel() * p.element_size()
                for m in models
                for p in m.state_dict().values()
            )
            * (TASKS if arm.startswith("history_") else 1),
            successor_loss=sum(cil[i][i] - cil[i + 1][i] for i in range(TASKS - 1))
            / (TASKS - 1),
            evaluation=[
                {k: v for k, v in row.items() if k not in ("cil", "til")}
                for row in rows
            ],
            **compute_cl_metrics_pair(cil, til),
            accuracy_matrix_cil=cil,
            accuracy_matrix_til=til,
            newest_prediction_share=[row["newest_share"] for row in rows],
            newest_task_accuracy=[row["cil"][i] for i, row in enumerate(rows)],
            wall_clock_sec=seconds,
            timing_group=f"{method}_seed{SEED}",
            peak_vram_mb=state["peak_mb"],
            extra_diagnostics=dict(
                boundaries=state["diagnostics"],
                device=(torch.cuda.get_device_name() if AMP else "cpu"),
                replay_per_bank=BATCH // banks,
            ),
        )
    return results


def result_path(method: str, arm: str) -> Path:
    return RESULTS / (
        f"{method}_{arm}_seq-cifar100_resnet18_bn_M{BUDGET}_seed{SEED}_ep{EPOCHS}.json"
    )


def read_group(method: str) -> dict[str, Record]:
    group = {}
    for arm in ARMS[method]:
        path = result_path(method, arm)
        if not path.exists():
            return {}
        try:
            record = json.loads(path.read_text())
            expected = protocol(method)
            if not RUN_QUEUE:
                expected.pop("use_amp")
            if any(record[key] != val for key, val in expected.items()):
                raise RuntimeError(f"Incompatible result: {path}")
            if record["ablation_mode"] != arm:
                return {}
            matrices = record["accuracy_matrix_cil"], record["accuracy_matrix_til"]
            for matrix in matrices:
                if len(matrix) != TASKS or any(
                    len(row) != TASKS or not all(0 <= v <= 1 for v in row)
                    for row in matrix
                ):
                    return {}
            if any(
                record[k] != v for k, v in compute_cl_metrics_pair(*matrices).items()
            ):
                return {}
            if (
                len(record["newest_prediction_share"]) != TASKS
                or record["wall_clock_sec"] <= 0
            ):
                return {}
            group[arm] = record
        except (KeyError, ValueError, TypeError):
            return {}
    return group


def write_csv(name: str, rows: list[Record], fields: list[str]) -> None:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    atomic_write_text(RESULTS / name, out.getvalue())


def groups() -> list[tuple[int, str]]:
    # Finish one full comparison first, then replicate.
    return [(seed, method) for seed in SEEDS for method in ARMS]


def summarize() -> str:
    global SEED
    saved = SEED
    times = []
    table = []
    per_arm = {arm: {} for arms in ARMS.values() for arm in arms}
    for SEED, method in groups():
        group = read_group(method)
        if not group:
            continue
        first = next(iter(group.values()))
        times.append(
            dict(
                training_group=first["timing_group"],
                readouts=len(group),
                seconds=round(first["wall_clock_sec"], 2),
                minutes=round(first["wall_clock_sec"] / 60, 2),
                device=first["extra_diagnostics"]["device"],
                peak_mb=round(first["peak_vram_mb"], 2),
            )
        )
        for arm, r in group.items():
            row = dict(
                seed=SEED,
                arm=arm,
                cil=r["class_il_avg_acc"],
                til=r["task_il_avg_acc"],
                forgetting=r["forgetting"],
                acquisition=r["task_end_diag_mean"],
                successor_loss=r["successor_loss"],
                latest=r["newest_task_accuracy"][-1],
                **r["evaluation"][-1],
                model_bytes=r["model_state_bytes"],
            )
            table.append(row)
            per_arm[arm][SEED] = row
    SEED = saved
    write_csv(
        "experiment_times.csv",
        times,
        "training_group readouts seconds minutes device peak_mb".split(),
    )
    write_csv(
        "summary_table.csv",
        table,
        "seed arm cil til forgetting acquisition successor_loss "
        "latest newest_share task_membership "
        "conditional_accuracy old_to_new test_nll model_bytes".split(),
    )
    lines = [
        "# 0739 on Split CIFAR-100",
        f"{TASKS} tasks, {EPOCHS} epochs per task, M={BUDGET}. Completed groups only.",
        "Each seed shares twin training across all readouts "
        "except single. History retains one pair per task.",
        "NLL uses the test set. Old to new measures the fraction "
        "of old images assigned to the latest task.",
        "",
        "| Arm | Seeds | Class-IL % | Sample SD (pp) | Task-IL % "
        "| Old to new % | Successor loss (pp) | Test NLL |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, by_seed in per_arm.items():
        if not by_seed:
            continue

        def avg(k: str, values: dict[int, Record] = by_seed) -> float:
            return statistics.mean(r[k] for r in values.values())

        sd = (
            f"{100 * statistics.stdev(r['cil'] for r in by_seed.values()):.2f}"
            if len(by_seed) > 1
            else "—"
        )
        lines.append(
            f"| {arm} | {','.join(map(str, by_seed))} "
            f"| {100 * avg('cil'):.2f} | {sd} "
            f"| {100 * avg('til'):.2f} | {100 * avg('old_to_new'):.2f} "
            f"| {100 * avg('successor_loss'):.2f} | {avg('test_nll'):.3f} |"
        )
    lines += ["", "## Paired Class-IL differences in percentage points", ""]
    for a, controls in (
        (
            "opposite",
            [
                "own",
                "fixed",
                "temperature",
                "newest_bias",
                "task_bias",
                "swapped_fit",
                "shuffled_labels",
                "single",
            ],
        ),
        ("history_opposite", ["history_own", "history_fixed", "opposite"]),
    ):
        for b in controls:
            seeds = sorted(per_arm[a].keys() & per_arm[b].keys())
            if not seeds:
                continue
            diff = [100 * (per_arm[a][i]["cil"] - per_arm[b][i]["cil"]) for i in seeds]
            details = ", ".join(
                f"seed {i} {d:+.2f}" for i, d in zip(seeds, diff, strict=True)
            )
            lines.append(
                f"- {a} minus {b} averaged {statistics.mean(diff):+.2f} ({details})."
            )
    lines += [
        "",
        "Recorded active minutes across training groups with "
        f"evaluation included {sum(t['seconds'] for t in times) / 60:.1f}.",
    ]
    report = "\n".join(lines) + "\n"
    atomic_write_text(RESULTS / "RESULTS_SUMMARY_TO_SHARE.md", report)
    return report


def main() -> None:
    global SEED
    if not DRIVE.is_dir():
        raise RuntimeError("Mount Drive using colab drivemount -s avgrs")
    if RUN_QUEUE and not QUICK_SMOKE_TEST and not AMP:
        raise RuntimeError("Select a GPU runtime for the full study")
    for folder in (CHECKPOINTS, RESULTS):
        folder.mkdir(parents=True, exist_ok=True)
    print("Output", ROOT, "Device", DEVICE, flush=True)
    if not RUN_QUEUE:
        print(summarize())
        return
    log = RESULTS / "queue_status.json"
    status = {}
    for SEED, method in groups():
        status[f"{method}_seed{SEED}"] = "complete" if read_group(method) else "pending"
    atomic_write_json(log, status)
    if "pending" in status.values():
        train, tests = load_split(True), load_split(False)
    for SEED, method in groups():
        key = f"{method}_seed{SEED}"
        path = CHECKPOINTS / f"{key}.pt"
        if status[key] == "complete":
            print("Skipping", key)
            continue
        status[key] = "running"
        atomic_write_json(log, status)
        try:
            print("Starting", key, flush=True)
            group = run_group(method, train, tests, path)
            for arm, result in group.items():
                atomic_write_json(result_path(method, arm), result)
            if read_group(method) != group:
                raise OSError("Result verification failed")
            status[key] = "complete"
            path.unlink(missing_ok=True)
            if method == TWIN:
                for t in range(TASKS - 1):
                    snapshot_path(t).unlink(missing_ok=True)
        except Exception:
            status[key] = traceback.format_exc()
            print(status[key], flush=True)
        atomic_write_json(log, status)
        summarize()
    print(summarize())
    if any(v != "complete" for v in status.values()):
        raise RuntimeError(f"Unfinished runs. See {log} and rerun to resume.")


if __name__ == "__main__":
    main()
