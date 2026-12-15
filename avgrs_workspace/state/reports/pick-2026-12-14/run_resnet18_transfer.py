"""AVGRS • CIFAR-100 transfer study • 50 epochs/task, seed 0, M=500.

From this directory, using the Google Colab CLI:
    colab new -s avgrs --gpu L4
    colab drivemount -s avgrs
    colab exec -s avgrs -f run_resnet18_transfer.py

Repeat exec to resume on the mounted Drive. Use one writer per output folder.
Set QUICK_SMOKE_TEST for two short tasks. RUN_QUEUE=False rebuilds the report.
Only restore your own checkpoints. They include Python RNG states.

Three training runs produce seven Class-IL results. The 0739 pair uses
persistent networks and disjoint 250-example archives. The 0849 classifiers
are refit on the same re-encoded, balanced replay after every task. Both
adaptations use learned ResNet features.
Historical BN references come from the supplied December 9 results.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import random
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
ROOT = DRIVE / "avgrs_pick_2026_12_15" / "resnet18_transfer"
if QUICK_SMOKE_TEST:
    ROOT = ROOT / "smoke_test"
RESULTS = ROOT / "results"
CHECKPOINTS = ROOT / "checkpoints"

SEED = 0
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
ARMS = {
    "exp_0739": ("opposite", "own", "fixed"),
    "exp_0849": ("conditional", "marginal", "shared"),
    "derpp": ("full",),
}
# Same CIFAR ResNet-18 BN, batch 32, seed 0 and M500. Times are historical.
HISTORICAL = {
    "cls_er": {
        "class_il_avg_acc": 0.4075,
        "task_il_avg_acc": 0.7649,
        "bwt": 0.089444,
        "forgetting": 0.258333,
        "task_end_diag_mean": 0.327,
        "wall_clock_sec": 2992.6812,
    },
    "er_ace": {
        "class_il_avg_acc": 0.3685,
        "task_il_avg_acc": 0.7678,
        "bwt": -0.416667,
        "forgetting": 0.416667,
        "task_end_diag_mean": 0.7435,
        "wall_clock_sec": 2466.0572,
    },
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


class ReservoirBuffer:
    """Vitter Algorithm R buffer for raw images and optional logits."""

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
        self.examples = torch.zeros((self.capacity, *sample_shape), dtype=torch.float32)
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
        ex_cpu = examples.detach().to("cpu", dtype=torch.float32)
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
        self, size: int, device: torch.device
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        n = min(int(size), self.num_stored)
        idx = torch.tensor(self.rng.sample(range(self.num_stored), n), dtype=torch.long)
        bx = self.examples[idx].to(device, non_blocking=True)
        by = self.labels[idx].to(device, non_blocking=True)
        bl = (
            self.logits[idx].to(device, non_blocking=True)
            if self.logits is not None
            else None
        )
        return bx, by, bl


_INITIAL = (1.0, 1.0, 0.0, 0.0)  # Unit logits, zero task-age corrections.


def fit_calibration(features: torch.Tensor, labels: torch.Tensor) -> torch.Tensor:
    # The four-variable objective is convex. Its exact Hessian is the
    # probability-weighted feature covariance plus the quadratic penalty.
    initial = torch.tensor(_INITIAL, dtype=torch.float64)
    if not len(labels):
        return initial.float()
    features = features.detach().cpu().double()
    labels = labels.cpu().long()
    counts = torch.bincount(labels, minlength=features.shape[1]).double()
    weights = counts[labels].reciprocal()
    weights /= weights.sum()
    truth = features[torch.arange(len(labels)), labels]
    theta = initial.clone()
    identity = torch.eye(len(initial), dtype=torch.float64)

    def objective(coefficients: torch.Tensor) -> torch.Tensor:
        scores = features @ coefficients
        nll = torch.logsumexp(scores, dim=1) - truth @ coefficients
        return weights @ nll + 0.01 * (coefficients - initial).square().sum()

    for _ in range(20):
        probabilities = (features @ theta).softmax(dim=1)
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
    return theta.float()


# Original exp_0849 rank-12 discriminant on learned 512-D features.
class JointDiscriminant:
    def __init__(
        self,
        dimension: int,
        classes: int,
        device: torch.device,
        seed: int,
        arm: str = "conditional",
    ) -> None:
        self.d = dimension
        self.r = min(12, dimension)
        self.device = device
        self.arm = arm
        generator = torch.Generator(device="cpu").manual_seed(seed + 4109)
        self.R = torch.linalg.qr(
            torch.randn(dimension, self.r, generator=generator), mode="reduced"
        ).Q.to(device)
        self.n = torch.zeros(classes, device=device)
        self.s = torch.zeros(classes, dimension, device=device)
        self.G = torch.zeros(dimension, dimension, device=device)
        self.J = {}
        self.cache = None
        self.current = False
        self.diagnostics = {
            "fits": 0,
            "retries": 0,
            "fit_fallbacks": 0,
            "class_fallbacks": [],
            "eigenvalue_repairs": 0,
            "H_norms": [],
            "nonfinite_scores": torch.zeros((), device=device, dtype=torch.long),
        }

    @torch.no_grad()
    def update(self, x: torch.Tensor, y: torch.Tensor) -> None:
        if not x.shape[0]:
            return
        self.current = False
        with torch.autocast(device_type=self.device.type, enabled=False):
            x = x.detach().float()
            self.G.addmm_(x.T, x)
            xr = x @ self.R
            for label in torch.unique(y).tolist():
                mask = y == label
                rows = x[mask]
                if label not in self.J:
                    self.J[label] = torch.zeros_like(self.R)
                self.J[label].addmm_(rows.T, xr[mask])
                self.s[label].add_(rows.sum(0))
                self.n[label] += rows.shape[0]

    def _small_factor(self, matrix: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        matrix = (matrix + matrix.transpose(-1, -2)) * 0.5
        eye = torch.eye(self.r, dtype=matrix.dtype, device=self.device)
        valid = torch.isfinite(matrix).all(dim=(-2, -1))
        matrix = torch.where(valid[..., None, None], matrix, eye)
        values, vectors = torch.linalg.eigh(matrix)
        repair = values[..., 0] < 1e-5
        self.diagnostics["eigenvalue_repairs"] += int(repair.sum().item())
        repaired = (vectors * values.clamp_min(1e-5).unsqueeze(-2)) @ vectors.transpose(
            -1, -2
        )
        matrix = torch.where(repair[..., None, None], repaired, matrix)
        factor, info = torch.linalg.cholesky_ex(matrix)
        valid = valid & (info == 0) & torch.isfinite(factor).all(dim=(-2, -1))
        return torch.where(valid[..., None, None], factor, eye), valid

    @torch.no_grad()
    def fit(self, seen: torch.Tensor) -> bool:
        self.current = False
        self.cache = None
        self.diagnostics["fits"] += 1
        self.diagnostics["H_norms"] = []
        try:
            with torch.autocast(device_type=self.device.type, enabled=False):
                if not torch.equal(self.n > 0, seen) or not bool(seen.any().item()):
                    raise ValueError("Inconsistent represented classes")
                self.cache = self._fit(seen.nonzero().flatten())
                self.current = True
        except (RuntimeError, ValueError):
            self.diagnostics["fit_fallbacks"] += 1
        return self.current

    def _fit(self, labels: torch.Tensor) -> dict:
        counts = self.n[labels].double()
        sums = self.s[labels].double()
        means = sums / counts[:, None]
        covariance = (self.G.double() - sums.T @ means) / counts.sum()
        covariance = (covariance + covariance.T) * 0.5
        if not bool(torch.isfinite(covariance).all().item()):
            raise ValueError("Invalid pooled covariance")
        penalty = (0.1 * covariance.diagonal().mean()).clamp_min(1e-6)
        pooled = covariance.clone()
        for attempt in range(5):
            pooled.diagonal().copy_(covariance.diagonal() + penalty)
            factor, info = torch.linalg.cholesky_ex(pooled)
            if int(info.item()) == 0:
                break
            if attempt == 4:
                raise ValueError("Invalid shared factor")
            self.diagnostics["retries"] += 1
            penalty *= 10.0
        center = means.mean(0)
        delta = means - center
        linear = torch.cholesky_solve(delta.T, factor)
        bias = -(center @ linear) - 0.5 * (delta * linear.T).sum(1)
        cache = {"labels": labels, "linear": linear.float(), "bias": bias.float()}
        if not bool(
            torch.isfinite(cache["linear"]).all().item()
            and torch.isfinite(cache["bias"]).all().item()
        ):
            raise ValueError("Invalid shared scores")
        if self.arm == "shared":
            return cache
        probe = self.R.double()
        pr = pooled @ probe
        small, valid = self._small_factor(probe.T @ pr)
        if not bool(valid.item()):
            raise ValueError("Invalid pooled probe factor")
        u = torch.linalg.solve_triangular(small, probe.T, upper=False).T
        pu = pooled @ u
        sr = covariance @ probe
        eye = torch.eye(self.r, dtype=torch.float64, device=self.device)
        cache["u"] = u.float()
        cache["centers"] = (means @ u).float()
        if not bool(
            torch.isfinite(cache["u"]).all().item()
            and torch.isfinite(cache["centers"]).all().item()
        ):
            raise ValueError("Invalid probe coordinates")
        parts = {"precision": [], "logdet": []}
        if self.arm == "conditional":
            parts.update({"A": [], "offset": [], "B": []})
        ordered = labels.tolist()
        for start in range(0, len(ordered), 16):
            subset = ordered[start : start + 16]
            mu = means[start : start + 16]
            n = counts[start : start + 16]
            sketch = torch.stack([self.J[c] for c in subset]).double()
            class_sr = (
                sketch / n[:, None, None] - mu[:, :, None] * (mu @ probe)[:, None, :]
            )
            cr = pr + 0.25 * (class_sr - sr)
            cu = torch.linalg.solve_triangular(
                small, cr.transpose(1, 2), upper=False
            ).transpose(1, 2)
            m = u.T @ cu
            m = (m + m.transpose(1, 2)) * 0.5
            chol, valid = self._small_factor(m)
            precision = (
                torch.cholesky_solve(eye.expand(len(subset), -1, -1), chol) - eye
            )
            logdet = 2.0 * chol.diagonal(dim1=1, dim2=2).log().sum(1)
            values = {"precision": precision, "logdet": logdet}
            if self.arm == "conditional":
                residual = cu - pu @ m
                h = torch.cholesky_solve(residual.transpose(1, 2), chol).transpose(1, 2)
                h = torch.where(valid[:, None, None], h, 0.0)
                rhs = h.transpose(0, 1).reshape(self.d, -1)
                a = (
                    torch.cholesky_solve(rhs, factor)
                    .reshape(self.d, len(subset), self.r)
                    .transpose(0, 1)
                )
                b = h.transpose(1, 2) @ a
                values.update(
                    {
                        "A": a,
                        "offset": (mu[:, :, None] * a).sum(1),
                        "B": (b + b.transpose(1, 2)) * 0.5,
                    }
                )
            for value in values.values():
                valid = valid & torch.isfinite(
                    value.float().reshape(len(subset), -1)
                ).all(1)
            failed = (~valid) & (n >= 2)
            self.diagnostics["class_fallbacks"].extend(
                [subset[i] for i in failed.nonzero().flatten().tolist()]
            )
            active = valid & (n >= 2)
            if self.arm == "conditional":
                self.diagnostics["H_norms"].extend(
                    torch.where(active, h.flatten(1).norm(dim=1), 0.0).tolist()
                )
            for key, value in values.items():
                mask = active.reshape(-1, *([1] * (value.ndim - 1)))
                parts[key].append(torch.where(mask, value, 0.0).float())
        for key, tensors in parts.items():
            cache[key] = torch.cat(tensors, dim=0)
        if "A" in cache:
            cache["A"] = cache["A"].transpose(0, 1).reshape(self.d, -1).contiguous()
        return cache

    @torch.no_grad()
    def components(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        with torch.autocast(device_type=self.device.type, enabled=False):
            x = x.float()
            cache = self.cache
            shared = x @ cache["linear"] + cache["bias"]
            if self.arm == "shared":
                return shared, torch.zeros_like(shared)
            t = (x @ cache["u"])[:, None, :] - cache["centers"]
            correction = -0.5 * (
                cache["logdet"]
                + torch.einsum("nkr,krs,nks->nk", t, cache["precision"], t)
            )
            if self.arm == "conditional":
                xa = (x @ cache["A"]).reshape(
                    x.shape[0], cache["labels"].numel(), self.r
                )
                correction += ((xa - cache["offset"]) * t).sum(2)
                correction -= 0.5 * torch.einsum("nkr,krs,nks->nk", t, cache["B"], t)
            return shared, correction


Split = tuple[torch.Tensor, torch.Tensor]
Models = list[MammothCifarResNet18]
Heads = dict[str, JointDiscriminant] | dict[str, list[torch.Tensor]] | None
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


def partition(labels: torch.Tensor, task: int) -> torch.Tensor:
    # The owner is fixed across every epoch. -1 means shared live data.
    # Each bank alone sees ~10% of each class and only archives that subset.
    owner = torch.full_like(labels, -1)
    rng = torch.Generator().manual_seed(SEED + 1009 + task)
    for label in labels.unique():
        idx = torch.where(labels == label)[0]
        idx = idx[torch.randperm(len(idx), generator=rng)]
        count = max(2, len(idx) // 10)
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


def derpp_loss(
    model: nn.Module,
    x: torch.Tensor,
    y: torch.Tensor,
    buffer: ReservoirBuffer,
    generator: torch.Generator,
) -> torch.Tensor:
    # Same two independent reservoir draws as the December 9 baseline.
    logits = model(augment(x, generator))
    loss = F.cross_entropy(logits.float(), y)
    if len(buffer):
        bx, _, targets = buffer.get_data(BATCH, DEVICE)
        loss = loss + 0.1 * F.mse_loss(model(augment(bx, generator)).float(), targets)
        bx, by, _ = buffer.get_data(BATCH, DEVICE)
        loss = loss + 0.5 * F.cross_entropy(model(augment(bx, generator)).float(), by)
    buffer.add_data(x, y, logits.detach().float())
    return loss


def train_epoch(
    models: Models,
    optimizers: list[torch.optim.SGD],
    scalers: list[torch.amp.GradScaler],
    loader: DataLoader,
    archives: list[Split | None],
    reservoir: ReservoirBuffer | None,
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
                if reservoir is not None:
                    loss = derpp_loss(model, inputs, targets, reservoir, generator)
                else:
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


@torch.no_grad()
def fit_readouts(
    method: str, models: Models, archives: list[Split | None], task: int
) -> tuple[Heads, Record]:
    for model in models:
        model.eval()
    if method == "derpp":
        return None, {"reservoir_capacity": BUDGET}
    diagnostics = {"archive_sizes": [len(y) for _, y in archives]}
    if method == "exp_0739":
        coefficients = {arm: [] for arm in ARMS[method]}
        for bank, model in enumerate(models):
            coefficients["fixed"].append(torch.tensor(_INITIAL, device=DEVICE))
            for arm, source in (("own", bank), ("opposite", 1 - bank)):
                images, labels = archives[source]
                logits = torch.cat([model(normalized(x)) for x in images.split(128)])
                features = calibration_features(logits, task)
                coefficients[arm].append(fit_calibration(features, labels).to(DEVICE))
        diagnostics["coefficients"] = {
            k: torch.stack(v).tolist() for k, v in coefficients.items()
        }
        return coefficients, diagnostics

    images, labels = archives[0]
    embeddings = torch.cat(
        [models[0].forward_features(normalized(x)) for x in images.split(128)]
    )
    heads = {}
    seen = torch.arange(CLASSES, device=DEVICE) < (task + 1) * CPT
    for arm in ARMS[method]:
        head = JointDiscriminant(512, CLASSES, DEVICE, SEED, arm)
        head.update(embeddings, labels.to(DEVICE))
        if not head.fit(seen) or head.diagnostics["class_fallbacks"]:
            raise RuntimeError(f"Failed to fit {arm} on task {task + 1}")
        heads[arm] = head
        diagnostics[arm] = {
            "eigenvalue_repairs": head.diagnostics["eigenvalue_repairs"]
        }
    return heads, diagnostics


def predictions(
    method: str, models: Models, heads: Heads, task: int, inputs: torch.Tensor
) -> dict[str, torch.Tensor]:
    if method == "derpp":
        return {"full": models[0](inputs)}
    if method == "exp_0739":
        features = [calibration_features(model(inputs), task) for model in models]
        return {
            arm: torch.stack(
                [(x @ w).softmax(1) for x, w in zip(features, weights, strict=True)]
            ).mean(0)
            for arm, weights in heads.items()
        }
    features = models[0].forward_features(inputs)
    output = {}
    for arm, head in heads.items():
        shared, correction = head.components(features)
        output[arm] = shared + correction
    return output


@torch.no_grad()
def evaluate(
    method: str,
    models: Models,
    archives: list[Split | None],
    task: int,
    tests: list[Split],
) -> tuple[dict[str, Record], Record]:
    heads, diagnostics = fit_readouts(method, models, archives, task)
    rows = {
        arm: {"cil": [0.0] * TASKS, "til": [0.0] * TASKS, "newest_share": 0.0}
        for arm in ARMS[method]
    }
    total = 0
    for test_id, (images, labels) in enumerate(tests[: task + 1]):
        start = test_id * CPT
        total += len(labels)
        for batch, target in zip(images.split(128), labels.split(128), strict=True):
            scores = predictions(method, models, heads, task, normalized(batch))
            for arm, logits in scores.items():
                if not torch.isfinite(logits).all():
                    raise FloatingPointError(f"Nonfinite {arm} scores")
                pred = logits.argmax(1).cpu()
                masked = logits[:, start : start + CPT].argmax(1).cpu() + start
                row = rows[arm]
                row["cil"][test_id] += int((pred == target).sum())
                row["til"][test_id] += int((masked == target).sum())
                row["newest_share"] += int((pred // CPT == task).sum())
        for row in rows.values():
            for metric in ("cil", "til"):
                row[metric][test_id] /= len(labels)
    for row in rows.values():
        row["newest_share"] /= total
    return rows, diagnostics


def protocol(method: str) -> Record:
    return dict(
        version=1,
        method=method,
        dataset="seq-cifar100",
        seed=SEED,
        tasks=TASKS,
        epochs_per_task=EPOCHS,
        backbone="resnet18_bn",
        buffer_size=BUDGET,
        batch_size=BATCH,
        lr=0.03 if method == "derpp" else 0.1,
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
    banks = 2 if method == "exp_0739" else 1
    models = [
        MammothCifarResNet18(num_classes=CLASSES).to(DEVICE) for _ in range(banks)
    ]
    generators = [torch.Generator().manual_seed(SEED + 23 + i) for i in range(banks)]
    scalers = [torch.amp.GradScaler("cuda", enabled=AMP) for _ in models]
    reservoir = None
    if method == "derpp":
        reservoir = ReservoirBuffer(BUDGET, (3, 32, 32), CLASSES, True, SEED + 11)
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
        saved_buffer = state.pop("reservoir")
        if reservoir is not None:
            reservoir.__dict__.update(saved_buffer)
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
                reservoir=vars(reservoir) if reservoir is not None else None,
            ),
        )

    for task in range(len(state["history"]), TASKS):
        images, labels = train[task]
        owner = partition(labels, task) if banks == 2 else torch.full_like(labels, -1)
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
                reservoir,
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
        if reservoir is None:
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
        rows, diagnostics = evaluate(method, models, state["archives"], task, tests)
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
            num_params=sum(p.numel() for m in models for p in m.parameters()),
            **compute_cl_metrics_pair(cil, til),
            accuracy_matrix_cil=cil,
            accuracy_matrix_til=til,
            newest_prediction_share=[row["newest_share"] for row in rows],
            newest_task_accuracy=[row["cil"][i] for i, row in enumerate(rows)],
            wall_clock_sec=seconds,
            timing_group=method,
            peak_vram_mb=state["peak_mb"],
            extra_diagnostics=dict(
                boundaries=state["diagnostics"],
                device=(torch.cuda.get_device_name() if AMP else "cpu"),
                replay_per_bank=BATCH // banks,
                alpha=0.1 if reservoir is not None else None,
                beta=0.5 if reservoir is not None else None,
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


def summarize() -> str:
    table, times = io.StringIO(), io.StringIO()
    writer, timer = csv.writer(table), csv.writer(times)
    timer.writerow(
        ["training_group", "readouts", "seconds", "minutes", "device", "peak_mb"]
    )
    columns = [
        "method",
        "arm",
        "source",
        "class_il_pct",
        "task_il_pct",
        "bwt_pp",
        "forgetting_pp",
        "acquisition_pct",
        "last_task_pct",
        "newest_prediction_pct",
    ]
    writer.writerow(columns)
    lines = [
        "# CIFAR-100 ResNet-18 transfer"
        + (" · smoke test" if QUICK_SMOKE_TEST else ""),
        "",
        f"Seed {SEED}, {EPOCHS} epochs per task, {BUDGET} replay slots. "
        "Each candidate shares training across its three readouts.",
        "",
        "| Method | Arm | Source | Class-IL % | Task-IL % | BWT pp | "
        "Forgetting pp | Acquisition % | Latest task % | Latest predictions % |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    comparisons = []
    total = 0.0

    def add_row(method: str, arm: str, source: str, result: Record) -> None:
        values = [
            result[key]
            for key in (
                "class_il_avg_acc",
                "task_il_avg_acc",
                "bwt",
                "forgetting",
                "task_end_diag_mean",
            )
        ]
        if source == "new":
            values.extend(
                [
                    result["newest_task_accuracy"][-1],
                    result["newest_prediction_share"][-1],
                ]
            )
        else:
            values.extend([None, None])
        row = [method, arm, source] + [
            f"{v * 100:.2f}" if v is not None else "" for v in values
        ]
        writer.writerow(row)
        lines.append("| " + " | ".join(row) + " |")

    for method, arms in ARMS.items():
        group = read_group(method)
        if not group:
            continue
        first = group[arms[0]]
        seconds = first["wall_clock_sec"]
        total += seconds
        timer.writerow(
            [
                method,
                len(group),
                round(seconds, 2),
                round(seconds / 60, 2),
                first["extra_diagnostics"]["device"],
                round(first["peak_vram_mb"], 2),
            ]
        )
        for arm, result in group.items():
            add_row(method, arm, "new", result)
            if arm != arms[0]:
                delta = first["class_il_avg_acc"] - result["class_il_avg_acc"]
                latest = (
                    first["newest_task_accuracy"][-1]
                    - result["newest_task_accuracy"][-1]
                )
                comparisons.append(
                    f"- {method} {arms[0]} minus {arm} gives {delta * 100:+.2f} pp "
                    f"overall and {latest * 100:+.2f} pp on the latest task."
                )
    if not QUICK_SMOKE_TEST:
        for method, result in HISTORICAL.items():
            add_row(method, "full", "Dec 9", result)
    lines += [
        "",
        "## Paired differences",
        "",
        *comparisons,
        "",
        f"Completed training groups took {total / 60:.1f} active minutes combined.",
        f"The latest task accounts for {100 / TASKS:.1f}% of test images. "
        "Latest predictions shows how often the model selects that task.",
        "",
        "0739 uses two encoders. 0849 fits three classifiers on one encoder. "
        "Compare arms within groups. The twin model has twice the parameters.",
    ]
    atomic_write_text(RESULTS / "summary_table.csv", table.getvalue())
    atomic_write_text(RESULTS / "experiment_times.csv", times.getvalue())
    report = "\n".join(lines) + "\n"
    atomic_write_text(RESULTS / "RESULTS_SUMMARY_TO_SHARE.md", report)
    return report


def main() -> None:
    if not DRIVE.is_dir():
        raise RuntimeError(
            "Mount Drive using colab drivemount -s avgrs before running."
        )
    if RUN_QUEUE and not QUICK_SMOKE_TEST and not AMP:
        raise RuntimeError("Select a GPU runtime for the full 50-epoch study.")
    for directory in (RESULTS, CHECKPOINTS):
        directory.mkdir(exist_ok=True, parents=True)
    print("Output:", ROOT, "Device:", DEVICE, flush=True)
    if not RUN_QUEUE:
        print(summarize())
        return
    status = {key: "complete" if read_group(key) else "pending" for key in ARMS}
    log = RESULTS / "queue_status.json"
    atomic_write_json(log, status)
    if "pending" in status.values():
        train, tests = load_split(True), load_split(False)
    for method in ARMS:
        path = CHECKPOINTS / f"{method}_seed{SEED}.pt"
        if status[method] == "complete":
            print("Skipping completed", method)
            continue
        status[method] = "running"
        atomic_write_json(log, status)
        try:
            group = run_group(method, train, tests, path)
            for arm, result in group.items():
                atomic_write_json(result_path(method, arm), result)
            if read_group(method) != group:
                raise OSError("Result verification failed")
            path.unlink(missing_ok=True)
            status[method] = "complete"
        except Exception:
            status[method] = traceback.format_exc()
            print(status[method], flush=True)
        atomic_write_json(log, status)
        summarize()
    print(summarize())
    if any(value != "complete" for value in status.values()):
        raise RuntimeError(f"Unfinished runs. See {log} and rerun to resume.")


if __name__ == "__main__":
    main()
