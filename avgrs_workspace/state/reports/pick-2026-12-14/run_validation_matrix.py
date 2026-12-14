"""AVGRS validation matrix for the Google Colab CLI.

From this file's directory, start and mount a session once:
    colab new -s avgrs --gpu T4
    colab drivemount -s avgrs
    colab exec -s avgrs -f run_validation_matrix.py

Repeat the exec command to resume. Mount Drive again on each new runtime.
The default scan runs ten seed-0 CIFAR-100 jobs. The fused notebook and
this script share results and trusted PyTorch checkpoints. Run one at a time.
"""


import copy
import csv
import gc
import json
import math
import os
import random
import time
import traceback
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import io
import types
import sys
import statistics

# Scan settings
DRIVE_ROOT = "/content/drive/MyDrive/avgrs_pick_2026_12_14"
QUICK_SMOKE_TEST = False
RUN_QUEUE = True
PRELIMINARY_SCAN = True
SCAN_CONTROLS = {
    'exp_0739': ['own'],
    'exp_0863': ['off', 'random'],
    'exp_0787': ['confidence_and_means', 'shuffled_pairing'],
    'exp_0849': ['marginal'],
}
if PRELIMINARY_SCAN:
    DATASETS = ['seq-cifar100']
    SEEDS = [0]
    RUN_STAGES = ['native', 'controls']
    METHODS = list(SCAN_CONTROLS)
else:
    RUN_STAGES = ["native", "controls", "50ep"]
    DATASETS = ["seq-cifar100", "seq-cifar10", "seq-mnist"]
    SEEDS = [0, 1, 2, 3, 4]
    METHODS = ['exp_0739', 'exp_0863', 'exp_0787', 'exp_0849', 'er', 'derpp', 'er_ace', 'cls_er']


REQUIRED_JSON_KEYS = (
    "method",
    "ablation_mode",
    "dataset",
    "backbone",
    "hyperparam_preset",
    "epochs_per_task",
    "buffer_size",
    "replay_batch_size",
    "seed",
    "num_params",
    "class_il_avg_acc",
    "task_il_avg_acc",
    "bwt",
    "forgetting",
    "avgrs_primary_score",
    "task_end_diag_mean",
    "accuracy_matrix_cil",
    "accuracy_matrix_til",
    "wall_clock_sec",
    "peak_vram_mb",
    "extra_diagnostics",
)

BASELINE_METHODS = ("er", "derpp", "er_ace", "cls_er")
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


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON file with indent=2."""
    atomic_write_text(path, json.dumps(payload, indent=2))


import numpy as np
import torch
import torch.nn.functional as F
from torch import nn
from torch.utils.data import DataLoader, TensorDataset
from torchvision import datasets

DATA_DIR = Path(DRIVE_ROOT) / "data"
OUTPUT_ROOT = Path(DRIVE_ROOT) / "smoke_test" if QUICK_SMOKE_TEST else Path(DRIVE_ROOT)
RESULTS_DIR = OUTPUT_ROOT / "results"
CHECKPOINT_DIR = OUTPUT_ROOT / "checkpoints"
DEVICE = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
DATASET_SPECS: dict[str, dict[str, Any]] = {
    "seq-cifar10": {
        "input_shape": (3, 32, 32),
        "num_tasks": 5,
        "num_classes": 10,
        "classes_per_task": 2,
        "in_channels": 3,
        "image_size": 32,
        "mean": (0.4914, 0.4822, 0.4465),
        "std": (0.2470, 0.2435, 0.2616),
    },
    "seq-cifar100": {
        "input_shape": (3, 32, 32),
        "num_tasks": 10,
        "num_classes": 100,
        "classes_per_task": 10,
        "in_channels": 3,
        "image_size": 32,
        "mean": (0.5071, 0.4867, 0.4408),
        "std": (0.2675, 0.2565, 0.2761),
    },
    "seq-mnist": {
        "input_shape": (1, 28, 28),
        "num_tasks": 5,
        "num_classes": 10,
        "classes_per_task": 2,
        "in_channels": 1,
        "image_size": 28,
        "mean": (0.1307,),
        "std": (0.3081,),
    },
}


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


def compute_single_matrix_metrics(accuracy_matrix: list[list[float]]) -> dict[str, float]:
    """Exact AVGRS continual-learning metrics (FAA, BWT, Final Forgetting, primary_score, Diag Mean)."""
    num_tasks = len(accuracy_matrix)
    final_row = accuracy_matrix[num_tasks - 1]
    avg_acc = float(sum(final_row) / num_tasks)
    diag_mean = float(sum(accuracy_matrix[i][i] for i in range(num_tasks)) / num_tasks)

    if num_tasks <= 1:
        bwt = 0.0
        forgetting = 0.0
    else:
        bwt = float(
            sum(final_row[j] - accuracy_matrix[j][j] for j in range(num_tasks - 1)) / (num_tasks - 1)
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
    """Compute standardized top-level fractional metrics for both Class-IL and Task-IL."""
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
_DATASET_TENSOR_CACHE: dict[
    tuple[str, str], tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]
] = {}


def _load_tv_datasets(dataset_name: str, data_dir: Path, tfm: Any = None) -> tuple[Any, Any]:
    root = str(data_dir)
    if dataset_name == "seq-cifar10":
        return (
            datasets.CIFAR10(root=root, train=True, download=True, transform=tfm),
            datasets.CIFAR10(root=root, train=False, download=True, transform=tfm),
        )
    if dataset_name == "seq-cifar100":
        return (
            datasets.CIFAR100(root=root, train=True, download=True, transform=tfm),
            datasets.CIFAR100(root=root, train=False, download=True, transform=tfm),
        )
    if dataset_name == "seq-mnist":
        return (
            datasets.MNIST(root=root, train=True, download=True, transform=tfm),
            datasets.MNIST(root=root, train=False, download=True, transform=tfm),
        )
    raise ValueError(f"Unsupported dataset: {dataset_name!r}")


def normalize_batch(
    x: torch.Tensor,
    mean: tuple[float, ...],
    std: tuple[float, ...],
) -> torch.Tensor:
    m = torch.tensor(mean, dtype=x.dtype, device=x.device).view(1, -1, 1, 1)
    s = torch.tensor(std, dtype=x.dtype, device=x.device).view(1, -1, 1, 1)
    return (x - m) / s


def _ds_to_float_tensor(ds: Any, dataset_name: str) -> torch.Tensor:
    """Convert raw CIFAR (N, H, W, 3) uint8 ndarray or MNIST (N, H, W) tensor to float32 [0, 1] NCHW."""
    raw = ds.data if isinstance(ds.data, torch.Tensor) else torch.from_numpy(ds.data)
    if dataset_name in ("seq-cifar10", "seq-cifar100"):
        return raw.permute(0, 3, 1, 2).float().div_(255.0)
    if dataset_name == "seq-mnist":
        return raw.unsqueeze(1).float().div_(255.0)
    raise ValueError(f"Unsupported dataset: {dataset_name!r}")


def _get_pretensorized_dataset(dataset_name, data_dir):
    key = (dataset_name, str(data_dir))
    if key not in _DATASET_TENSOR_CACHE:
        _DATASET_TENSOR_CACHE.clear()
        train_ds, eval_ds = _load_tv_datasets(dataset_name, data_dir)
        _DATASET_TENSOR_CACHE[key] = (
            _ds_to_float_tensor(train_ds, dataset_name),
            torch.as_tensor(train_ds.targets, dtype=torch.long),
            _ds_to_float_tensor(eval_ds, dataset_name),
            torch.as_tensor(eval_ds.targets, dtype=torch.long),
        )
    return _DATASET_TENSOR_CACHE[key]


def _gather_crop_2d(
    padded: torch.Tensor,
    top: torch.Tensor,
    left: torch.Tensor,
    height: int,
    width: int,
) -> torch.Tensor:
    """Vectorized per-sample (height, width) crop from (B, C, H_p, W_p) via torch.gather."""
    b, c, _, w_pad = padded.shape
    device = padded.device
    rows = top[:, None] + torch.arange(height, device=device)[None, :]
    cols = left[:, None] + torch.arange(width, device=device)[None, :]
    row_idx = rows[:, None, :, None].expand(b, c, height, w_pad)
    cropped_h = torch.gather(padded, 2, row_idx)
    col_idx = cols[:, None, None, :].expand(b, c, height, width)
    return torch.gather(cropped_h, 3, col_idx)


def build_mammoth_dataloaders(
    dataset_name: str,
    data_dir: Path,
    batch_size: int,
    seed: int = 0,
    quick_smoke_test: bool = False,
    num_workers: int = 2,
) -> tuple[list[tuple[int, tuple[int, ...], DataLoader, DataLoader]], dict[str, Any]]:
    """Exact Notebook 00 loader: pre-tensorized raw [0,1] float32 RAM TensorDatasets."""
    _ = num_workers  # Pre-tensorized RAM TensorDatasets avoid worker process/pickling overhead.
    spec = dict(DATASET_SPECS[dataset_name])
    x_tr, tr_targets, x_ev, ev_targets = _get_pretensorized_dataset(
        dataset_name=dataset_name,
        data_dir=data_dir,
    )

    cpt = int(spec["classes_per_task"])
    rng = random.Random(seed)
    pin_mem = torch.cuda.is_available()

    tasks = []
    for tid in range(int(spec["num_tasks"])):
        class_ids = tuple(range(tid * cpt, (tid + 1) * cpt))
        tr_idx: list[int] = []
        ev_idx: list[int] = []
        for cls_id in class_ids:
            c_tr = torch.where(tr_targets == cls_id)[0].tolist()
            c_ev = torch.where(ev_targets == cls_id)[0].tolist()
            if quick_smoke_test:
                cap_tr = max(8, 128 // cpt)
                cap_ev = max(4, 64 // cpt)
                rng.shuffle(c_tr)
                rng.shuffle(c_ev)
                c_tr = c_tr[:cap_tr]
                c_ev = c_ev[:cap_ev]
            tr_idx.extend(c_tr)
            ev_idx.extend(c_ev)

        tr_idx_t = torch.as_tensor(tr_idx, dtype=torch.long)
        ev_idx_t = torch.as_tensor(ev_idx, dtype=torch.long)
        g = torch.Generator()
        g.manual_seed(seed * 100 + tid)
        tr_loader = DataLoader(
            TensorDataset(x_tr[tr_idx_t], tr_targets[tr_idx_t]),
            batch_size=batch_size,
            shuffle=True,
            generator=g,
            num_workers=0,
            pin_memory=pin_mem,
        )
        ev_loader = DataLoader(
            TensorDataset(x_ev[ev_idx_t], ev_targets[ev_idx_t]),
            batch_size=128,
            shuffle=False,
            num_workers=0,
            pin_memory=pin_mem,
        )
        tasks.append((tid, class_ids, tr_loader, ev_loader))
    return tasks, spec


def apply_mammoth_train_transform(
    x_raw: torch.Tensor,
    dataset_name: str,
    mean: tuple[float, ...],
    std: tuple[float, ...],
    gen: torch.Generator | None = None,
) -> torch.Tensor:
    """Apply Mammoth RandomCrop(32, pad=4) + RandomHorizontalFlip (CIFAR only) + Normalize."""
    out = x_raw
    if dataset_name in ("seq-cifar10", "seq-cifar100") and out.ndim == 4 and out.shape[0] > 0:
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


@dataclass(frozen=True)
class TaskSpec:
    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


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
        self.conv1 = nn.Conv2d(in_planes, planes, kernel_size=3, stride=stride, padding=1, bias=False)
        self.bn1 = _make_norm2d(planes, norm_type, gn_groups)
        self.conv2 = nn.Conv2d(planes, planes, kernel_size=3, stride=1, padding=1, bias=False)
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
    """Canonical CIFAR ResNet-18 (3x3 stride-1 conv1, no maxpool; ~11.17M/11.22M params)."""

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
        self.conv1 = nn.Conv2d(in_channels, 64, kernel_size=3, stride=1, padding=1, bias=False)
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


class MammothMLP100(nn.Module):
    """Buzzega et al. (2020) / Mammoth standard Seq-MNIST 784->100->100->10 ReLU MLP."""

    def __init__(self, input_dim: int = 784, num_classes: int = 10) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.Flatten(),
            nn.Linear(input_dim, 100),
            nn.ReLU(inplace=True),
            nn.Linear(100, 100),
            nn.ReLU(inplace=True),
            nn.Linear(100, num_classes),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


def build_mammoth_backbone(backbone_name: str, spec: dict[str, Any]) -> nn.Module:
    if backbone_name == "resnet18_bn":
        return MammothCifarResNet18(spec["in_channels"], spec["num_classes"], norm_type="bn")
    if backbone_name == "resnet18_gn":
        return MammothCifarResNet18(spec["in_channels"], spec["num_classes"], norm_type="gn", gn_groups=8)
    if backbone_name == "mlp_100":
        input_dim = int(spec["in_channels"]) * int(spec["image_size"]) * int(spec["image_size"])
        return MammothMLP100(input_dim=input_dim, num_classes=int(spec["num_classes"]))
    raise ValueError(f"Unsupported baseline backbone: {backbone_name!r}")


# --- Notebook 01 (exp_0030) Backbones ---
def get_baseline_preset(
    method: str,
    dataset: str,
    buffer_size: int,
    quick_smoke_test: bool = False,
    epochs_override: int | None = None,
    replay_batch_size_override: int | None = None,
) -> dict[str, Any]:
    """Return exact Mammoth / CLS-ER Table S4 / X-DER hyperparameters."""
    method = method.lower()
    dataset = dataset.lower()
    if dataset == "seq-cifar10":
        base: dict[str, Any] = {
            "epochs_per_task": 50,
            "batch_size": 32,
            "replay_batch_size": 32,
            "momentum": 0.0,
            "weight_decay": 0.0,
            "lr_milestones": [],
            "lr_gamma": 0.1,
        }
        if method == "er":
            base.update({"lr": 0.1})
        elif method == "derpp":
            alpha = 0.2 if buffer_size <= 200 else 0.1
            base.update({"lr": 0.03, "alpha": alpha, "beta": 0.5})
        elif method == "er_ace":
            base.update({"lr": 0.03})
        elif method == "cls_er":
            if buffer_size <= 200:
                r_p, r_s = 0.3, 0.1
            elif buffer_size <= 500:
                r_p, r_s = 0.9, 0.1
            else:
                r_p, r_s = 1.0, 0.8
            base.update(
                {
                    "lr": 0.1,
                    "lambda_cls": 0.15,
                    "alpha_p": 0.999,
                    "alpha_s": 0.999,
                    "r_p": r_p,
                    "r_s": r_s,
                }
            )
        else:
            raise ValueError(f"Unknown baseline method: {method!r}")
    elif dataset == "seq-cifar100":
        base = {
            "epochs_per_task": 50,
            "batch_size": 32,
            "replay_batch_size": 32,
            "momentum": 0.0,
            "weight_decay": 0.0,
            "lr_milestones": [35, 45],
            "lr_gamma": 0.1,
        }
        if method == "er":
            base.update({"lr": 0.1})
        elif method == "derpp":
            alpha = 0.1 if buffer_size <= 500 else 0.2
            base.update({"lr": 0.03, "alpha": alpha, "beta": 0.5})
        elif method == "er_ace":
            base.update({"lr": 0.03})
        elif method == "cls_er":
            r_p, r_s = (0.1, 0.05) if buffer_size <= 200 else (0.7, 0.1)
            base.update(
                {
                    "lr": 0.1,
                    "lambda_cls": 0.15,
                    "alpha_p": 0.999,
                    "alpha_s": 0.999,
                    "r_p": r_p,
                    "r_s": r_s,
                }
            )
        else:
            raise ValueError(f"Unknown baseline method: {method!r}")
    elif dataset == "seq-mnist":
        base = {
            "epochs_per_task": 1,
            "batch_size": 10,
            "replay_batch_size": 32,
            "momentum": 0.0,
            "weight_decay": 0.0,
            "lr_milestones": [],
            "lr_gamma": 0.1,
        }
        if method == "er":
            base.update({"lr": 0.1})
        elif method == "derpp":
            base.update({"lr": 0.03, "alpha": 0.2, "beta": 0.5})
        elif method == "er_ace":
            base.update({"lr": 0.03})
        elif method == "cls_er":
            lr = 0.03 if buffer_size <= 200 else 0.1
            mbs = 128 if buffer_size <= 200 else 32
            base.update(
                {
                    "lr": lr,
                    "replay_batch_size": mbs,
                    "lambda_cls": 2.0,
                    "alpha_p": 0.99,
                    "alpha_s": 0.99,
                    "r_p": 1.0,
                    "r_s": 0.9,
                }
            )
        else:
            raise ValueError(f"Unknown baseline method: {method!r}")
    else:
        raise ValueError(f"Unknown dataset: {dataset!r}")

    if epochs_override is not None:
        base["epochs_per_task"] = int(epochs_override)
    if replay_batch_size_override is not None:
        base["replay_batch_size"] = int(replay_batch_size_override)
    if quick_smoke_test:
        base["epochs_per_task"] = 2
        if base["lr_milestones"]:
            base["lr_milestones"] = [1]
    return base


class ReservoirBuffer:
    """Vitter Algorithm R episodic buffer storing raw [0,1] float32 tensors (+ optional logits)."""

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

    def get_data(self, size: int, device: torch.device) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        n = min(int(size), self.num_stored)
        idx = torch.tensor(self.rng.sample(range(self.num_stored), n), dtype=torch.long)
        bx = self.examples[idx].to(device, non_blocking=True)
        by = self.labels[idx].to(device, non_blocking=True)
        bl = self.logits[idx].to(device, non_blocking=True) if self.logits is not None else None
        return bx, by, bl

    def state_dict(self) -> dict[str, Any]:
        return {
            "num_seen": self.num_seen,
            "num_stored": self.num_stored,
            "examples": self.examples[: self.num_stored].clone(),
            "labels": self.labels[: self.num_stored].clone(),
            "logits": self.logits[: self.num_stored].clone() if self.logits is not None else None,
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


def update_ema_model(ema_model: nn.Module, working_model: nn.Module, alpha: float) -> None:
    with torch.no_grad():
        for p_ema, p_w in zip(ema_model.parameters(), working_model.parameters(), strict=True):
            p_ema.data.mul_(alpha).add_(p_w.data, alpha=1.0 - alpha)
        for b_ema, b_w in zip(ema_model.buffers(), working_model.buffers(), strict=True):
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
        backbone_name: str,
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
        self.backbone_name = backbone_name
        self.spec = spec
        self.preset = preset
        self.device = device
        self.use_amp = bool(use_amp and device.type == "cuda")
        self.scaler = torch.amp.GradScaler("cuda", enabled=True) if self.use_amp else None

        sample_shape = (int(spec["in_channels"]), int(spec["image_size"]), int(spec["image_size"]))
        self.buffer = ReservoirBuffer(
            capacity=buffer_size,
            sample_shape=sample_shape,
            num_classes=int(spec["num_classes"]),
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

        self.seen_classes = torch.zeros((int(spec["num_classes"]),), dtype=torch.bool, device=device)
        self.optimizer = self._make_optimizer()

    def _make_optimizer(self) -> torch.optim.SGD:
        return torch.optim.SGD(
            self.model.parameters(),
            lr=float(self.preset["lr"]),
            momentum=float(self.preset["momentum"]),
            weight_decay=float(self.preset["weight_decay"]),
        )

    def _make_scheduler(self) -> torch.optim.lr_scheduler.MultiStepLR | None:
        milestones = self.preset.get("lr_milestones", [])
        if milestones:
            return torch.optim.lr_scheduler.MultiStepLR(
                self.optimizer,
                milestones=list(milestones),
                gamma=float(self.preset.get("lr_gamma", 0.1)),
            )
        return None

    def get_eval_model(self) -> nn.Module:
        if self.method == "cls_er" and self.stable_model is not None:
            return self.stable_model
        return self.model

    def observe_batch(self, x_raw: torch.Tensor, y: torch.Tensor) -> float:
        x_raw_dev = x_raw.to(self.device, dtype=torch.float32, non_blocking=True)
        y_dev = y.to(self.device, dtype=torch.long, non_blocking=True)
        mean, std = self.spec["mean"], self.spec["std"]

        present = torch.unique(y_dev, sorted=True)
        self.seen_classes[present] = True

        self.model.train()
        self.optimizer.zero_grad(set_to_none=True)

        x_cur = apply_mammoth_train_transform(x_raw_dev, self.dataset_name, mean, std, self.aug_gen)
        has_past = len(self.buffer) > 0
        mbs = int(self.preset["replay_batch_size"])

        amp_ctx = torch.amp.autocast("cuda", enabled=True) if self.use_amp else nullcontext()
        with amp_ctx:
            if self.method == "er":
                if has_past:
                    bx, by, _ = self.buffer.get_data(mbs, self.device)
                    bx_aug = apply_mammoth_train_transform(bx, self.dataset_name, mean, std, self.aug_gen)
                    logits = self.model(torch.cat([x_cur, bx_aug], dim=0))
                    loss = F.cross_entropy(logits.float(), torch.cat([y_dev, by], dim=0))
                else:
                    if self.backbone_name == "resnet18_bn" and x_cur.shape[0] < 2:
                        self.model.eval()
                    logits = self.model(x_cur)
                    loss = F.cross_entropy(logits.float(), y_dev)
                store_logits = None

            elif self.method == "derpp":
                if self.backbone_name == "resnet18_bn" and x_cur.shape[0] < 2:
                    self.model.eval()
                logits_cur = self.model(x_cur)
                if self.backbone_name == "resnet18_bn" and not self.model.training:
                    self.model.train()
                loss = F.cross_entropy(logits_cur.float(), y_dev)
                if has_past:
                    bx1, _, bl1 = self.buffer.get_data(mbs, self.device)
                    bx1_aug = apply_mammoth_train_transform(bx1, self.dataset_name, mean, std, self.aug_gen)
                    loss = loss + float(self.preset["alpha"]) * F.mse_loss(self.model(bx1_aug).float(), bl1)

                    bx2, by2, _ = self.buffer.get_data(mbs, self.device)
                    bx2_aug = apply_mammoth_train_transform(bx2, self.dataset_name, mean, std, self.aug_gen)
                    loss = loss + float(self.preset["beta"]) * F.cross_entropy(self.model(bx2_aug).float(), by2)
                store_logits = logits_cur.detach().float()

            elif self.method == "er_ace":
                if self.backbone_name == "resnet18_bn" and x_cur.shape[0] < 2:
                    self.model.eval()
                logits_cur = self.model(x_cur)
                if self.backbone_name == "resnet18_bn" and not self.model.training:
                    self.model.train()
                cur_idx = present
                y_cur_local = torch.searchsorted(cur_idx, y_dev)
                loss = F.cross_entropy(logits_cur[:, cur_idx].float(), y_cur_local)
                if has_past:
                    bx, by, _ = self.buffer.get_data(mbs, self.device)
                    bx_aug = apply_mammoth_train_transform(bx, self.dataset_name, mean, std, self.aug_gen)
                    logits_rep = self.model(bx_aug)
                    seen_idx = torch.nonzero(self.seen_classes, as_tuple=False).squeeze(1)
                    y_rep_local = torch.searchsorted(seen_idx, by)
                    loss = loss + F.cross_entropy(logits_rep[:, seen_idx].float(), y_rep_local)
                store_logits = None

            elif self.method == "cls_er":
                assert self.plastic_model is not None and self.stable_model is not None
                if has_past:
                    bx, by, _ = self.buffer.get_data(mbs, self.device)
                    bx_aug = apply_mammoth_train_transform(bx, self.dataset_name, mean, std, self.aug_gen)
                    logits_all = self.model(torch.cat([x_cur, bx_aug], dim=0))
                    n_cur = x_cur.shape[0]
                    logits_rep = logits_all[n_cur:].float()
                    loss_ce = F.cross_entropy(logits_all.float(), torch.cat([y_dev, by], dim=0))

                    with torch.no_grad():
                        logits_p = self.plastic_model(bx_aug).float()
                        logits_s = self.stable_model(bx_aug).float()
                        prob_p = F.softmax(logits_p, dim=-1).gather(1, by.unsqueeze(1)).squeeze(1)
                        prob_s = F.softmax(logits_s, dim=-1).gather(1, by.unsqueeze(1)).squeeze(1)
                        target_logits = torch.where((prob_p > prob_s).unsqueeze(1), logits_p, logits_s)

                    loss = loss_ce + float(self.preset["lambda_cls"]) * F.mse_loss(logits_rep, target_logits)
                else:
                    if self.backbone_name == "resnet18_bn" and x_cur.shape[0] < 2:
                        self.model.eval()
                    logits_cur = self.model(x_cur)
                    loss = F.cross_entropy(logits_cur.float(), y_dev)
                store_logits = None
            else:
                raise ValueError(f"Unsupported baseline method: {self.method!r}")

        if self.scaler is not None:
            self.scaler.scale(loss).backward()
            self.scaler.step(self.optimizer)
            self.scaler.update()
        else:
            loss.backward()
            self.optimizer.step()

        if self.method == "cls_er":
            assert self.plastic_model is not None and self.stable_model is not None
            if self.ema_rng.random() < float(self.preset["r_p"]):
                update_ema_model(self.plastic_model, self.model, float(self.preset["alpha_p"]))
            if self.ema_rng.random() < float(self.preset["r_s"]):
                update_ema_model(self.stable_model, self.model, float(self.preset["alpha_s"]))

        self.buffer.add_data(x_raw_dev, y_dev, logits=store_logits)
        return float(loss.detach().item())


# Embedded snapshots keep checkpoint module names identical across runtimes.
REVISIONS = {'exp_0739': 'fca26ee281ce0adb95f6745c0ba5c9eabfeec259', 'exp_0863': '313f2cc2157d3289777a63ef6c7f5e3a83dc3ac8', 'exp_0787': '1e27e533d973583951ee922220f195d78c710b48', 'exp_0849': 'e1026fd3bf245926f51e1914cf28f0880ac257c5'}
CONTROLS = {
    "exp_0739": {
        "own": {
            "calibration": "own"
        },
        "fixed": {
            "calibration": "fixed"
        }
    },
    "exp_0863": {
        "random": {
            "auxiliary_rival_mode": "random"
        },
        "off": {
            "auxiliary_rival_mode": "off"
        },
        "blind": {
            "auxiliary_fit": "blind_softmax"
        },
        "ridge": {
            "auxiliary_fit": "parent_ridge"
        },
        "identity_mean": {
            "identity_shift_control": True,
            "mean_only_ridge_control": True
        },
        "shift_mean": {
            "mean_only_ridge_control": True
        },
        "identity_correlation": {
            "identity_shift_control": True
        }
    },
    "exp_0787": {
        "confidence_and_means": {
            "router_variant": "confidence_and_means"
        },
        "shuffled_pairing": {
            "router_variant": "shuffled_pairing"
        }
    },
    "exp_0849": {
        "parent": {
            "joint_readout": "parent"
        },
        "shared": {
            "joint_readout": "shared"
        },
        "marginal": {
            "joint_readout": "marginal"
        },
        "identity_mean": {
            "identity_shift_control": True,
            "mean_only_ridge_control": True
        },
        "shift_mean": {
            "mean_only_ridge_control": True
        },
        "identity_correlation": {
            "identity_shift_control": True
        }
    }
}
SOURCES = {}


# exp_0739 · twin bank calibration
SOURCES['exp_0739'] = {}
SOURCES['exp_0739']['interface'] = r'''from abc import ABC, abstractmethod
from dataclasses import dataclass

import torch


@dataclass(frozen=True)
class TaskSpec:
    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


class BaseLearner(ABC):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        self.spec = spec
        self.hparams = dict(hparams)

    @abstractmethod
    def on_task_start(self, task_id: int) -> None: ...

    @abstractmethod
    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float: ...

    @abstractmethod
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor: ...

    @abstractmethod
    def on_task_end(self, task_id: int) -> None: ...
'''
SOURCES['exp_0739']['candidate'] = r'''import math

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from .interface import BaseLearner, TaskSpec

_BUDGET = 245760
_INITIAL = (1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0)
_MASK64 = (1 << 64) - 1


def _bytes(tensor: torch.Tensor) -> int:
    return tensor.numel() * tensor.element_size()


def _encode(x: torch.Tensor) -> torch.Tensor:
    values = x.detach().to(device='cpu', dtype=torch.float32).flatten(1).numpy()
    low = values.min(axis=1, keepdims=True)
    span = values.max(axis=1, keepdims=True) - low
    scale = np.where(span > 0, span / 15.0, 1.0)
    codes = np.clip(np.rint((values - low) / scale), 0, 15).astype(np.uint8)
    if codes.shape[1] % 2:
        codes = np.pad(codes, ((0, 0), (0, 1)))
    packed = codes[:, 0::2] | (codes[:, 1::2] << 4)
    metadata = np.concatenate((low, scale), axis=1)
    metadata = np.clip(metadata, -65504.0, 65504.0).astype(np.float16)
    return torch.from_numpy(np.concatenate((packed, metadata.view(np.uint8)), axis=1))


def _decode(records: torch.Tensor, shape: tuple[int, ...]) -> torch.Tensor:
    data = records.contiguous().numpy()
    metadata = data[:, -4:].copy().view(np.float16).astype(np.float32)
    packed = data[:, :-4]
    values = np.empty((len(data), 2 * packed.shape[1]), dtype=np.float32)
    values[:, 0::2] = packed & 15
    values[:, 1::2] = packed >> 4
    values *= metadata[:, 1:2]
    values += metadata[:, 0:1]
    return torch.from_numpy(values[:, :math.prod(shape)].reshape((len(data), *shape)))


def _mix64(values: np.ndarray) -> np.ndarray:
    with np.errstate(over='ignore'):
        values = (values ^ (values >> 30)) * np.uint64(0xBF58476D1CE4E5B9)
        values = (values ^ (values >> 27)) * np.uint64(0x94D049BB133111EB)
        return values ^ (values >> 31)


def _hashes(records: torch.Tensor, seed: int) -> np.ndarray:
    data = records.contiguous().numpy()
    padding = (-data.shape[1]) % 8
    if padding:
        data = np.pad(data, ((0, 0), (0, padding)))
    words = data.view('<u8')
    with np.errstate(over='ignore'):
        offsets = np.arange(1, words.shape[1] + 1, dtype=np.uint64)
        offsets *= np.uint64(0x9E3779B97F4A7C15)
        offsets += np.uint64(seed & _MASK64)
        mixed = _mix64(words + offsets[None, :])
        return _mix64(np.bitwise_xor.reduce(mixed, axis=1) + np.uint64(seed & _MASK64))


class _Archive:
    def __init__(self, capacity: int, record_width: int) -> None:
        self.data = torch.zeros((2, capacity, record_width), dtype=torch.uint8)
        self.labels = torch.zeros((2, capacity), dtype=torch.int16)
        self.priority = torch.zeros((2, capacity), dtype=torch.int64)
        self.sizes = torch.zeros(2, dtype=torch.int32)

    def tensors(self) -> tuple[torch.Tensor, ...]:
        return self.data, self.labels, self.priority, self.sizes

    def read(self, bank: int) -> tuple[torch.Tensor, torch.Tensor]:
        n = int(self.sizes[bank])
        return self.data[bank, :n], self.labels[bank, :n].long()

    def insert(self, bank: int, data: torch.Tensor, labels: torch.Tensor,
               priorities: torch.Tensor) -> None:
        capacity = self.data.shape[1]
        if not len(data) or not capacity:
            return
        n = int(self.sizes[bank])
        data = torch.cat((self.data[bank, :n], data))
        labels = torch.cat((self.labels[bank, :n], labels.to(torch.int16)))
        priorities = torch.cat((self.priority[bank, :n], priorities))
        # Stable ordering keeps the original record on a repeated presentation.
        order = np.argsort(priorities.numpy(), kind='stable')
        unique = []
        previous = None
        ties = set()
        for index in order.tolist():
            priority = int(priorities[index])
            if priority != previous:
                ties.clear()
                previous = priority
            key = data[index].numpy().tobytes()
            if key not in ties:
                unique.append(index)
                ties.add(key)
        # Round-robin ranks redistribute unused class quotas. Priority breaks
        # ties at the last partially filled rank and orders each class.
        counts = {}
        ranked = []
        for index in unique:
            label = int(labels[index])
            rank = counts.get(label, 0)
            counts[label] = rank + 1
            ranked.append((rank, int(priorities[index]), index))
        selected = [entry[2] for entry in sorted(ranked)[:capacity]]
        n = len(selected)
        self.sizes[bank] = n
        self.data[bank, :n].copy_(data[selected])
        self.labels[bank, :n].copy_(labels[selected])
        self.priority[bank, :n].copy_(priorities[selected])


class _Module(nn.Module):
    def __init__(self, shape: tuple[int, ...], classes: int, width: int,
                 projection_seed: int) -> None:
        super().__init__()
        self.image = len(shape) == 3
        self.projection_seed = projection_seed
        if self.image:
            layers = []
            channels = shape[0]
            for i, out in enumerate((24, 24, 32, 32, 48)):
                layers.extend((nn.Conv2d(channels, out, 3, padding=1, bias=False),
                               nn.BatchNorm2d(out), nn.ReLU()))
                if i in (1, 3):
                    layers.append(nn.MaxPool2d(2, ceil_mode=True))
                channels = out
            layers.extend((nn.AdaptiveAvgPool2d(1), nn.Flatten()))
            self.encoder = nn.Sequential(*layers)
            width = 48
        else:
            self.encoder = nn.Sequential(
                nn.Linear(256, width, bias=False), nn.ReLU(),
                nn.Linear(width, width, bias=False), nn.ReLU(),
            )
        self.head = nn.Linear(width, classes, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if not self.image:
            x = x.flatten(1)
            generator = torch.Generator().manual_seed(self.projection_seed)
            buckets = torch.randint(256, (x.shape[1],), generator=generator)
            signs = torch.randint(2, (x.shape[1],), generator=generator) * 2 - 1
            projected = x.new_zeros((len(x), 256))
            projected.scatter_add_(1, buckets.to(x.device).expand(len(x), -1),
                                   x * signs.to(x.device, dtype=x.dtype))
            x = projected
        features = F.normalize(self.encoder(x), dim=1, eps=1e-6)
        return 12.0 * F.linear(features, F.normalize(self.head.weight, dim=1, eps=1e-6))

    @torch.no_grad()
    def freeze(self, seen: torch.Tensor) -> tuple[torch.Tensor, ...]:
        tensors = []
        for layer in self.modules():
            if isinstance(layer, (nn.Conv2d, nn.Linear)):
                weight = layer.weight.detach()
                if layer is self.head:
                    weight = weight.index_select(0, seen.to(weight.device))
                scale = weight.flatten(1).abs().amax(dim=1).clamp_min(1e-12) / 127.0
                view = scale.view(-1, *([1] * (weight.ndim - 1)))
                quantized = (weight / view).round().clamp(-127, 127).to(torch.int8)
                tensors.extend((quantized.cpu(), scale.float().cpu()))
            elif isinstance(layer, nn.BatchNorm2d):
                moments = torch.stack((layer.weight, layer.bias, layer.running_mean,
                                       layer.running_var))
                tensors.append(moments.half().cpu())
        return tuple(tensors)

    @torch.no_grad()
    def restore(self, tensors: tuple[torch.Tensor, ...], seen: torch.Tensor) -> None:
        source = iter(tensors)
        for layer in self.modules():
            if isinstance(layer, (nn.Conv2d, nn.Linear)):
                quantized, scale = next(source), next(source)
                weight = quantized.float() * scale.view(-1, *([1] * (quantized.ndim - 1)))
                if layer is self.head:
                    layer.weight.index_copy_(0, seen, weight)
                else:
                    layer.weight.copy_(weight)
            elif isinstance(layer, nn.BatchNorm2d):
                moments = next(source).float()
                layer.weight.copy_(moments[0])
                layer.bias.copy_(moments[1])
                layer.running_mean.copy_(moments[2])
                layer.running_var.copy_(moments[3])


def _fit(features: torch.Tensor, labels: torch.Tensor) -> torch.Tensor:
    # The seven-variable objective is convex. Its exact Hessian is the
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
    identity = torch.eye(7, dtype=torch.float64)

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
        flat = weighted.reshape(-1, 7)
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


class CandidateLearner(BaseLearner):
    """Two exposure-disjoint rehearsal banks with cross-fitted readouts."""

    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        self.device = torch.device(spec.device)
        self.seed = int(hparams.get('seed', 0)) & ((1 << 63) - 1)
        self.lr = float(hparams.get('lr', 0.05))
        self.momentum = float(hparams.get('momentum', 0.9))
        self.decay = float(hparams.get('weight_decay', 0.0005))
        self.arm = str(hparams.get('calibration', 'opposite'))
        if self.arm not in ('opposite', 'own', 'fixed'):
            raise ValueError('calibration must be opposite, own, or fixed')
        self.chunk = max(1, int(hparams.get('eval_batch_size', 128)))
        if spec.num_classes > 32768:
            raise ValueError('Class identifiers must fit in signed 16-bit archive labels')
        self.birth = torch.full((spec.num_classes,), -1, dtype=torch.int32)
        self.coefficients = torch.tensor([_INITIAL, _INITIAL], dtype=torch.float32)
        self.archives: list[_Archive] = []
        self.frozen: list[tuple[tuple[torch.Tensor, ...], ...]] = []
        self.active: list[_Module] = []
        self.optimizers: list[torch.optim.SGD] = []
        self.observed = None
        self.current_task_id = None
        self.step = 0
        self.exposure_violations = 0
        self.peak_training_tensor_bytes = 0
        self.peak_cuda_bytes = 0
        self.record_width = (math.prod(spec.input_shape) + 1) // 2 + 4
        self.width = 96
        # The serialized header uses 64-bit slots for dimensions, seeds,
        # settings, counters, and the calibration mode. Task positions and
        # bank identity follow directly from their tensor partitions.
        self.header_bytes = 8 * (18 + len(spec.input_shape))
        if len(spec.input_shape) != 3:
            while self.width > 1 and self._remaining() < 0:
                self.width -= 1
        remaining = self._remaining()
        if remaining < 0:
            raise ValueError('The two frozen encoders exceed the per-task budget')
        self.capacity = min(50, remaining // (2 * (self.record_width + 10)))

    def _remaining(self) -> int:
        classes = self.spec.num_classes
        if len(self.spec.input_shape) == 3:
            channels = self.spec.input_shape[0]
            weights = 0
            rows = 0
            for out in (24, 24, 32, 32, 48):
                weights += 9 * channels * out
                rows += out
                channels = out
            module_bytes = weights + 48 * classes + 4 * (rows + classes) + 8 * rows
        else:
            width = self.width
            module_bytes = width * (256 + width + classes) + 4 * (2 * width + classes)
        metadata = self.header_bytes + _bytes(self.birth) + _bytes(self.coefficients)
        return _BUDGET - 2 * module_bytes - metadata - 8

    def _serialized_bytes(self) -> int:
        total = self.header_bytes + _bytes(self.birth) + _bytes(self.coefficients)
        total += sum(_bytes(t) for archive in self.archives for t in archive.tensors())
        total += sum(_bytes(t) for pair in self.frozen for module in pair for t in module)
        return total

    def memory_report(self) -> dict:
        return {
            'serialized_bytes': self._serialized_bytes(),
            'budget_bytes': _BUDGET * len(self.archives),
            'archive_capacity_per_bank_per_task': self.capacity,
            'peak_training_tensor_bytes_lower_bound': self.peak_training_tensor_bytes,
            'cuda_allocator_peak_bytes': self.peak_cuda_bytes if self.device.type == 'cuda' else None,
            'exposure_violations': self.exposure_violations,
            'calibration': self.arm,
            'seed': self.seed,
            'lr': self.lr,
            'momentum': self.momentum,
            'weight_decay': self.decay,
            'vector_width': self.width if len(self.spec.input_shape) != 3 else None,
        }

    def _observe_memory(self, batch_bytes: int) -> None:
        total = self._serialized_bytes() + batch_bytes
        if self.observed is not None:
            total += _bytes(self.observed)
        for module in self.active:
            total += sum(_bytes(buffer) for buffer in module.buffers())
            for parameter in module.parameters():
                total += _bytes(parameter)
                if parameter.grad is not None:
                    total += _bytes(parameter.grad)
        for optimizer in self.optimizers:
            for state in optimizer.state.values():
                total += sum(_bytes(value) for value in state.values() if torch.is_tensor(value))
        self.peak_training_tensor_bytes = max(self.peak_training_tensor_bytes, total)
        if self.device.type == 'cuda':
            self.peak_cuda_bytes = max(self.peak_cuda_bytes,
                                       torch.cuda.max_memory_allocated(self.device))

    def _seen(self, boundary: int) -> torch.Tensor:
        return torch.where((self.birth >= 0) & (self.birth <= boundary))[0]

    def _new_module(self, bank: int, boundary: int) -> _Module:
        # Reconstruction must not advance training or data-order RNG streams.
        with torch.random.fork_rng(devices=[]):
            init_seed = (self.seed + 104729 * (boundary + 1) + 1000003 * bank) % (1 << 63)
            torch.default_generator.manual_seed(init_seed)
            return _Module(self.spec.input_shape, self.spec.num_classes, self.width,
                           (self.seed + 7919) % (1 << 63))

    def on_task_start(self, task_id: int) -> None:
        if self.current_task_id is not None:
            raise RuntimeError('The preceding task is still active')
        boundary = len(self.frozen)
        self.current_task_id = task_id
        self.step = 0
        self.observed = torch.zeros((2, self.spec.num_classes), dtype=torch.bool)
        self.archives.append(_Archive(self.capacity, self.record_width))
        for bank in range(2):
            module = self._new_module(bank, boundary)
            if boundary:
                module.restore(self.frozen[-1][bank], self._seen(boundary - 1))
            self.active.append(module.to(self.device))
            self.optimizers.append(torch.optim.SGD(
                module.parameters(), lr=self.lr, momentum=self.momentum,
                weight_decay=self.decay,
            ))
        self._observe_memory(0)

    def _replay(self, bank: int, count: int) -> tuple[torch.Tensor, torch.Tensor]:
        empty = (torch.empty((0, self.record_width), dtype=torch.uint8),
                 torch.empty(0, dtype=torch.long))
        if not count or len(self.archives) <= 1:
            return empty
        sources = [archive.read(bank) for archive in self.archives[:-1]]
        labels = torch.cat([source[1] for source in sources])
        if not len(labels):
            return empty
        generator = torch.Generator().manual_seed(
            (self.seed + 65537 * len(self.frozen) + 1009 * self.step + bank) % (1 << 63)
        )
        classes = labels.unique()
        draws = []
        while len(draws) < count:
            permutation = torch.randperm(len(classes), generator=generator)
            draws.extend(classes[permutation].tolist())
        offsets = np.cumsum([len(source[1]) for source in sources])
        records = []
        for label in draws[:count]:
            choices = torch.where(labels == label)[0]
            index = int(choices[torch.randint(len(choices), (), generator=generator)])
            source = int(np.searchsorted(offsets, index, side='right'))
            start = int(offsets[source - 1]) if source else 0
            records.append(sources[source][0][index - start])
        return torch.stack(records), torch.tensor(draws[:count], dtype=torch.long)

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        if self.current_task_id != task_id:
            raise RuntimeError('Call on_task_start before training a task')
        if not len(x):
            return 0.0
        encoded = _encode(x)
        labels = y.detach().to(device='cpu', dtype=torch.long).reshape(-1)
        exposure = torch.from_numpy((_hashes(encoded, self.seed) % 10).astype(np.int64))
        priority = torch.from_numpy(
            _hashes(encoded, self.seed ^ 0xD1B54A32D192ED03).view(np.int64)
        )
        boundary = len(self.frozen)
        current_labels = labels.unique()
        incoming = current_labels[self.birth[current_labels] < 0]
        self.birth[incoming] = boundary
        old = self._seen(boundary - 1)
        losses = []
        for bank in range(2):
            exclusive = exposure == bank
            eligible = exposure != (1 - bank)
            self.archives[-1].insert(bank, encoded[exclusive], labels[exclusive],
                                     priority[exclusive])
            live_y = labels[eligible]
            live_count = len(live_y)
            if not live_count:
                continue
            self.observed[bank, live_y] = True
            current = torch.where(self.observed[bank])[0]
            requested = min(32, (live_count + 1) // 3)
            replay_x, replay_y = self._replay(bank, requested)
            replay_count = len(replay_y)
            records = torch.cat((encoded[eligible], replay_x))
            inputs = _decode(records, self.spec.input_shape).to(self.device)
            targets = torch.cat((live_y, replay_y)).to(self.device)
            prior = torch.zeros(self.spec.num_classes, dtype=torch.float32)
            prior[current] += live_count / (len(targets) * len(current))
            if replay_count:
                prior[old] += replay_count / (len(targets) * len(old))
            adjustment = prior.log().to(self.device)
            module = self.active[bank]
            module.train()
            if len(targets) == 1 and len(self.spec.input_shape) == 3:
                height, width = self.spec.input_shape[-2:]
                if math.ceil(height / 4) * math.ceil(width / 4) == 1:
                    for layer in module.modules():
                        if isinstance(layer, nn.BatchNorm2d):
                            layer.train(False)
            optimizer = self.optimizers[bank]
            optimizer.zero_grad(set_to_none=True)
            logits = module(inputs)
            loss = F.cross_entropy(logits + adjustment, targets)
            loss.backward()
            optimizer.step()
            losses.append(float(loss.detach().item()))
            self._observe_memory(sum(_bytes(t) for t in (
                encoded, labels, exposure, priority, inputs, targets, records, logits,
                replay_x, replay_y, adjustment,
            )))
        self.step += 1
        return sum(losses) / len(losses) if losses else 0.0

    @torch.no_grad()
    def _features(self, records: torch.Tensor, bank: int) -> tuple[torch.Tensor, torch.Tensor]:
        last = len(self.frozen) - 1 + int(bool(self.active))
        seen = self._seen(last)
        owners = self.birth[seen].long()
        features = torch.zeros((len(records), len(seen), 7), dtype=torch.float32)
        if not len(seen):
            return features, seen
        groups = [torch.where(owners == j)[0] for j in range(last + 1)]
        for j in range(last + 1):
            visible = torch.where(owners <= j)[0]
            if not len(visible):
                continue
            class_ids = seen[visible]
            if j < len(self.frozen):
                module = self._new_module(bank, j)
                module.restore(self.frozen[j][bank], class_ids)
                module.to(self.device)
            else:
                module = self.active[bank]
            module.train(False)
            index = class_ids.to(self.device)
            for start in range(0, len(records), self.chunk):
                stop = min(start + self.chunk, len(records))
                inputs = _decode(records[start:stop], self.spec.input_shape).to(self.device)
                scores = module(inputs).index_select(1, index).cpu()
                overall = torch.logsumexp(scores, dim=1, keepdim=True) - math.log(len(visible))
                for birth in range(j + 1):
                    group = groups[birth]
                    if not len(group):
                        continue
                    local = torch.searchsorted(visible, group)
                    logits = scores.index_select(1, local)
                    member = torch.logsumexp(logits, dim=1, keepdim=True) - math.log(len(group))
                    within = logits - member
                    membership = member - overall
                    if birth == j:
                        features[start:stop, group, 0] = within
                        features[start:stop, group, 1] = membership
                    else:
                        features[start:stop, group, 2] += within / (last - birth)
                        features[start:stop, group, 3] += membership / (last - birth)
                    if j == last:
                        features[start:stop, group, 4] = logits - overall
                del inputs, scores
            del module
        features[:, :, 5] = (last - owners).float() / max(1, last)
        features[:, :, 6] = (owners == last).float()
        return features, seen

    @torch.no_grad()
    def set_calibration(self, mode: str) -> None:
        """Refit a matched readout from the same completed checkpoints."""
        if mode not in ('opposite', 'own', 'fixed'):
            raise ValueError('Unknown calibration mode')
        if self.active:
            raise RuntimeError('Calibration is fitted at completed boundaries')
        self.arm = mode
        self.coefficients[:] = torch.tensor(_INITIAL)
        if mode == 'fixed' or not self.frozen:
            return
        for bank in range(2):
            source = 1 - bank if mode == 'opposite' else bank
            partitions = [archive.read(source) for archive in self.archives]
            labels = torch.cat([part[1] for part in partitions])
            if not len(labels):
                continue
            records = torch.cat([part[0] for part in partitions])
            features, seen = self._features(records, bank)
            local_labels = torch.searchsorted(seen, labels)
            self.coefficients[bank] = _fit(features, local_labels)
            del features, records

    @torch.no_grad()
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:
        output = torch.full((len(x), self.spec.num_classes), math.log(1e-30),
                            dtype=torch.float32, device=self.device)
        if not len(x):
            return output
        records = _encode(x)
        averaged = None
        for bank in range(2):
            features, seen = self._features(records, bank)
            if not len(seen):
                return output.fill_(-math.log(self.spec.num_classes))
            probabilities = (features @ self.coefficients[bank]).softmax(dim=1)
            if averaged is None:
                averaged = probabilities * 0.5
            else:
                averaged.add_(probabilities, alpha=0.5)
            del features
        output[:, seen.to(self.device)] = averaged.clamp_min(1e-30).log().to(self.device)
        return output

    def on_task_end(self, task_id: int) -> None:
        if self.current_task_id != task_id:
            raise RuntimeError('Task boundary does not match the active task')
        seen = self._seen(len(self.frozen))
        for bank in range(2):
            records, _ = self.archives[-1].read(bank)
            if len(records):
                assignment = _hashes(records, self.seed) % 10
                self.exposure_violations += int(np.count_nonzero(assignment != bank))
        if self.exposure_violations:
            raise RuntimeError('An archive contains an ineligible exposure')
        self.frozen.append(tuple(module.freeze(seen) for module in self.active))
        self._observe_memory(0)
        self.optimizers.clear()
        self.active.clear()
        self.observed = None
        self.current_task_id = None
        self.step = 0
        if self._serialized_bytes() > _BUDGET * len(self.frozen):
            raise RuntimeError('Persistent state exceeded its serialized byte budget')
        self.set_calibration(self.arm)
        self._observe_memory(0)
'''


# exp_0863 · rival covariance
SOURCES['exp_0863'] = {}
SOURCES['exp_0863']['interface'] = r'''from abc import ABC, abstractmethod
from dataclasses import dataclass

import torch


@dataclass(frozen=True)
class TaskSpec:
    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


class BaseLearner(ABC):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        self.spec = spec
        self.hparams = dict(hparams)

    @abstractmethod
    def on_task_start(self, task_id: int) -> None: ...

    @abstractmethod
    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float: ...

    @abstractmethod
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor: ...

    @abstractmethod
    def on_task_end(self, task_id: int) -> None: ...
'''
SOURCES['exp_0863']['joint_discriminant'] = r'''"""Streaming discriminant for fixed vector representations."""

import torch


class JointDiscriminant:
    def __init__(self, dimension: int, classes: int, device: torch.device, seed: int, arm: str = 'conditional') -> None:
        self.d = dimension
        self.r = min(12, dimension)
        self.device = device
        self.arm = arm
        self.seed_for_auxiliary = seed + 72000
        generator = torch.Generator(device='cpu').manual_seed(seed + 4109)
        self.R = torch.linalg.qr(torch.randn(dimension, self.r, generator=generator), mode='reduced').Q.to(device)
        self.n = torch.zeros(classes, device=device)
        self.s = torch.zeros(classes, dimension, device=device)
        self.G = torch.zeros(dimension, dimension, device=device)
        self.J = {}
        self.cache = None
        self.current = False
        self.diagnostics = {'fits': 0, 'retries': 0, 'fit_fallbacks': 0, 'class_fallbacks': [], 'eigenvalue_repairs': 0, 'H_norms': [], 'nonfinite_scores': torch.zeros((), device=device, dtype=torch.long)}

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

    @torch.no_grad()
    def auxiliary_snapshot(self, owners: list[int], active: int, mode: str) -> dict | None:
        """Build read-only compact covariance corrections from observed moments."""
        labels = [i for i in range(self.n.numel()) if self.n[i].item() >= 16 and i in self.J]
        targets = [i for i in labels if owners[i] == active]
        if len(labels) < 2 or not targets or active < 0:
            return None
        try:
            probe = self.R.double()
            means = torch.stack([(self.s[c].double() / self.n[c].double()) @ probe for c in labels])
            covariances = []
            for i, c in enumerate(labels):
                covariance = probe.T @ self.J[c].double() / self.n[c].double() - torch.outer(means[i], means[i])
                covariances.append((covariance + covariance.T) * 0.5)
            covariances = torch.stack(covariances)
            pooled = covariances.mean(0)
            if not bool(torch.isfinite(pooled).all().item() and torch.isfinite(means).all().item()):
                return None
            eye = torch.eye(self.r, dtype=torch.float64, device=self.device)
            jitter = (0.1 * pooled.trace() / self.r).clamp_min(1e-6)
            factor = None
            for _ in range(5):
                candidate, info = torch.linalg.cholesky_ex(pooled + jitter * eye)
                if int(info.item()) == 0:
                    factor = candidate
                    break
                jitter = jitter * 10.0
            if factor is None:
                return None
            white_means = torch.linalg.solve_triangular(factor, means.T, upper=False).T
            centered = white_means - white_means.mean(0)
            u, singular, _ = torch.linalg.svd(centered.T, full_matrices=False)
            tolerance = singular[0] * max(centered.shape) * torch.finfo(singular.dtype).eps
            rank = min(4, self.r - 1, int((singular > tolerance).sum().item()))
            projector = eye - u[:, :rank] @ u[:, :rank].T
            left = torch.linalg.solve_triangular(factor, covariances, upper=False)
            white_cov = torch.linalg.solve_triangular(factor, left.transpose(1, 2), upper=False)
            white_cov = (white_cov + white_cov.transpose(1, 2)) * 0.5
            distances = torch.cdist(white_means, white_means).square()
            generator = torch.Generator(device='cpu').manual_seed(self.seed_for_auxiliary + int(self.n.sum().item()))
            entries = {}
            diagnostics = {'ranks': {}, 'near_rivals': {}, 'rivals': {}, 'overlap': {}}
            for target in targets:
                index = labels.index(target)
                ordered = sorted((j for j in range(len(labels)) if j != index), key=lambda j: (float(distances[index, j].item()), labels[j]))
                width = min(3, len(ordered))
                near = ordered[:width]
                if mode == 'random':
                    order = torch.randperm(len(ordered), generator=generator)[:width].tolist()
                    chosen = [ordered[j] for j in order]
                else:
                    chosen = near
                def spectrum(rivals, target_index=index):
                    delta = white_cov[target_index] - white_cov[rivals].mean(0)
                    delta = projector @ delta @ projector
                    values, vectors = torch.linalg.eigh((delta + delta.T) * 0.5)
                    order = values.abs().argsort(descending=True, stable=True)
                    return values[order], vectors[:, order]
                near_values, _ = spectrum(near)
                cap = min(4, self.r - rank, int((near_values.abs() > 1e-5).sum().item()))
                values, vectors = spectrum(chosen)
                retained = min(cap, int((values.abs() > 1e-5).sum().item()))
                diagnostics['ranks'][target] = retained
                diagnostics['near_rivals'][target] = [labels[j] for j in near]
                diagnostics['rivals'][target] = [labels[j] for j in chosen]
                diagnostics['overlap'][target] = len(set(near) & set(chosen)) / width
                if retained == 0:
                    entries[target] = None
                    continue
                basis = vectors[:, :retained]
                compact = 0.5 * torch.eye(retained, dtype=torch.float64, device=self.device) + 0.5 * (basis.T @ white_cov[index] @ basis)
                eigenvalues, eigenvectors = torch.linalg.eigh((compact + compact.T) * 0.5)
                eigenvalues = eigenvalues.clamp_min(1e-5)
                inverse = (eigenvectors * eigenvalues.reciprocal().unsqueeze(0)) @ eigenvectors.T
                projection = torch.linalg.solve_triangular(factor.T, basis, upper=True)
                entries[target] = (projection.float(), means[index].float(), (inverse - torch.eye(retained, dtype=torch.float64, device=self.device)).float(), eigenvalues.log().sum().float())
            if not any(value is not None for value in entries.values()):
                return None
            return {'entries': entries, 'probe': self.R, 'diagnostics': diagnostics}
        except RuntimeError:
            return None

    @staticmethod
    @torch.no_grad()
    def auxiliary_scores(snapshot: dict, x: torch.Tensor, classes: list[int]) -> torch.Tensor | None:
        entries = snapshot['entries']
        if any(label not in entries for label in classes):
            return None
        projected = x.detach().float() @ snapshot['probe']
        columns = []
        for label in classes:
            entry = entries[label]
            if entry is None:
                columns.append(projected.new_zeros(projected.shape[0]))
            else:
                projection, mean, correction, logdet = entry
                residual = (projected - mean) @ projection
                columns.append(-0.5 * (logdet + (residual @ correction * residual).sum(1)))
        scores = torch.stack(columns, dim=1)
        return scores if bool(torch.isfinite(scores).all().item()) else None

    def _small_factor(self, matrix: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        matrix = (matrix + matrix.transpose(-1, -2)) * 0.5
        eye = torch.eye(self.r, dtype=matrix.dtype, device=self.device)
        valid = torch.isfinite(matrix).all(dim=(-2, -1))
        matrix = torch.where(valid[..., None, None], matrix, eye)
        values, vectors = torch.linalg.eigh(matrix)
        repair = values[..., 0] < 1e-5
        self.diagnostics['eigenvalue_repairs'] += int(repair.sum().item())
        repaired = (vectors * values.clamp_min(1e-5).unsqueeze(-2)) @ vectors.transpose(-1, -2)
        matrix = torch.where(repair[..., None, None], repaired, matrix)
        factor, info = torch.linalg.cholesky_ex(matrix)
        valid = valid & (info == 0) & torch.isfinite(factor).all(dim=(-2, -1))
        return torch.where(valid[..., None, None], factor, eye), valid

    @torch.no_grad()
    def fit(self, seen: torch.Tensor) -> bool:
        self.current = False
        self.cache = None
        self.diagnostics['fits'] += 1
        self.diagnostics['H_norms'] = []
        try:
            with torch.autocast(device_type=self.device.type, enabled=False):
                if not torch.equal(self.n > 0, seen) or not bool(seen.any().item()):
                    raise ValueError('Inconsistent represented classes')
                self.cache = self._fit(seen.nonzero().flatten())
                self.current = True
        except (RuntimeError, ValueError):
            self.diagnostics['fit_fallbacks'] += 1
        return self.current

    def _fit(self, labels: torch.Tensor) -> dict:
        counts = self.n[labels].double()
        sums = self.s[labels].double()
        means = sums / counts[:, None]
        covariance = (self.G.double() - sums.T @ means) / counts.sum()
        covariance = (covariance + covariance.T) * 0.5
        if not bool(torch.isfinite(covariance).all().item()):
            raise ValueError('Invalid pooled covariance')
        penalty = (0.1 * covariance.diagonal().mean()).clamp_min(1e-6)
        pooled = covariance.clone()
        for attempt in range(5):
            pooled.diagonal().copy_(covariance.diagonal() + penalty)
            factor, info = torch.linalg.cholesky_ex(pooled)
            if int(info.item()) == 0:
                break
            if attempt == 4:
                raise ValueError('Invalid shared factor')
            self.diagnostics['retries'] += 1
            penalty *= 10.0
        center = means.mean(0)
        delta = means - center
        linear = torch.cholesky_solve(delta.T, factor)
        bias = -(center @ linear) - 0.5 * (delta * linear.T).sum(1)
        cache = {'labels': labels, 'linear': linear.float(), 'bias': bias.float()}
        if not bool(torch.isfinite(cache['linear']).all().item() and torch.isfinite(cache['bias']).all().item()):
            raise ValueError('Invalid shared scores')
        if self.arm == 'shared':
            return cache
        probe = self.R.double()
        pr = pooled @ probe
        small, valid = self._small_factor(probe.T @ pr)
        if not bool(valid.item()):
            raise ValueError('Invalid pooled probe factor')
        u = torch.linalg.solve_triangular(small, probe.T, upper=False).T
        pu = pooled @ u
        sr = covariance @ probe
        eye = torch.eye(self.r, dtype=torch.float64, device=self.device)
        cache['u'] = u.float()
        cache['centers'] = (means @ u).float()
        if not bool(torch.isfinite(cache['u']).all().item() and torch.isfinite(cache['centers']).all().item()):
            raise ValueError('Invalid probe coordinates')
        parts = {'precision': [], 'logdet': []}
        if self.arm == 'conditional':
            parts.update({'A': [], 'offset': [], 'B': []})
        ordered = labels.tolist()
        for start in range(0, len(ordered), 16):
            subset = ordered[start:start + 16]
            mu = means[start:start + 16]
            n = counts[start:start + 16]
            sketch = torch.stack([self.J[c] for c in subset]).double()
            class_sr = sketch / n[:, None, None] - mu[:, :, None] * (mu @ probe)[:, None, :]
            cr = pr + 0.25 * (class_sr - sr)
            cu = torch.linalg.solve_triangular(small, cr.transpose(1, 2), upper=False).transpose(1, 2)
            m = u.T @ cu
            m = (m + m.transpose(1, 2)) * 0.5
            chol, valid = self._small_factor(m)
            precision = torch.cholesky_solve(eye.expand(len(subset), -1, -1), chol) - eye
            logdet = 2.0 * chol.diagonal(dim1=1, dim2=2).log().sum(1)
            values = {'precision': precision, 'logdet': logdet}
            if self.arm == 'conditional':
                residual = cu - pu @ m
                h = torch.cholesky_solve(residual.transpose(1, 2), chol).transpose(1, 2)
                h = torch.where(valid[:, None, None], h, 0.0)
                rhs = h.transpose(0, 1).reshape(self.d, -1)
                a = torch.cholesky_solve(rhs, factor).reshape(self.d, len(subset), self.r).transpose(0, 1)
                b = h.transpose(1, 2) @ a
                values.update({'A': a, 'offset': (mu[:, :, None] * a).sum(1), 'B': (b + b.transpose(1, 2)) * 0.5})
            for value in values.values():
                valid = valid & torch.isfinite(value.float().reshape(len(subset), -1)).all(1)
            failed = (~valid) & (n >= 2)
            self.diagnostics['class_fallbacks'].extend([subset[i] for i in failed.nonzero().flatten().tolist()])
            active = valid & (n >= 2)
            if self.arm == 'conditional':
                self.diagnostics['H_norms'].extend(torch.where(active, h.flatten(1).norm(dim=1), 0.0).tolist())
            for key, value in values.items():
                mask = active.reshape(-1, *([1] * (value.ndim - 1)))
                parts[key].append(torch.where(mask, value, 0.0).float())
        for key, tensors in parts.items():
            cache[key] = torch.cat(tensors, dim=0)
        if 'A' in cache:
            cache['A'] = cache['A'].transpose(0, 1).reshape(self.d, -1).contiguous()
        return cache

    @torch.no_grad()
    def components(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        with torch.autocast(device_type=self.device.type, enabled=False):
            x = x.float()
            cache = self.cache
            shared = x @ cache['linear'] + cache['bias']
            if self.arm == 'shared':
                return shared, torch.zeros_like(shared)
            t = (x @ cache['u'])[:, None, :] - cache['centers']
            correction = -0.5 * (cache['logdet'] + torch.einsum('nkr,krs,nks->nk', t, cache['precision'], t))
            if self.arm == 'conditional':
                xa = (x @ cache['A']).reshape(x.shape[0], cache['labels'].numel(), self.r)
                correction += ((xa - cache['offset']) * t).sum(2)
                correction -= 0.5 * torch.einsum('nkr,krs,nks->nk', t, cache['B'], t)
            return shared, correction
'''
SOURCES['exp_0863']['candidate'] = r'''import math

import torch
import torch.nn.functional as F
from torch import nn

from .interface import BaseLearner, TaskSpec

from .joint_discriminant import JointDiscriminant


class SpatialBranch(nn.Module):
    def __init__(self, num_classes: int) -> None:
        super().__init__()
        self.mixer = nn.Sequential(
            nn.Conv2d(43, 16, 1), nn.GroupNorm(4, 16), nn.ReLU(),
            nn.Conv2d(16, 16, 3, padding=1, groups=16),
            nn.Conv2d(16, 16, 1), nn.GroupNorm(4, 16), nn.ReLU(),
            nn.AdaptiveAvgPool2d((2, 2)), nn.Flatten(),
        )
        self.output = nn.Linear(64, num_classes)
        nn.init.zeros_(self.output.weight)
        nn.init.zeros_(self.output.bias)
        self.detail = nn.Conv2d(129, 4, 1, bias=False)
        nn.init.zeros_(self.detail.weight)
        self.detail_gate = nn.Conv2d(43, 4, 1, bias=True)
        nn.init.zeros_(self.detail_gate.weight)
        nn.init.zeros_(self.detail_gate.bias)

    def forward(self, coarse: torch.Tensor, detail: torch.Tensor) -> torch.Tensor:
        projected = self.mixer[0](coarse)
        residual = self.detail(detail)
        gain = 1.0 + torch.tanh(self.detail_gate(coarse))
        projected = torch.cat((projected[:, :4] + gain * residual, projected[:, 4:]), dim=1)
        for layer in list(self.mixer)[1:]:
            projected = layer(projected)
        return projected


class _SpatialLearner(BaseLearner):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        self.device = torch.device(spec.device)
        self.num_classes = int(spec.num_classes)
        self.seed = int(hparams.get("seed", 0))
        self.refresh_every = max(1, int(hparams.get("refresh_every", 32)))
        self.ridge_frac = float(hparams.get("ridge_frac", 0.1))
        self.spatial = len(spec.input_shape) == 3
        self.rgb = self.spatial and int(spec.input_shape[0]) == 3
        self.joint_readout = hparams.get('joint_readout', 'conditional')
        if self.joint_readout not in ('parent', 'shared', 'marginal', 'conditional'):
            raise ValueError('Unknown joint_readout')
        self.joint = None
        self.control = bool(hparams.get("coactivation_control", False))
        self.pooled_control = bool(hparams.get("pooled_covariance_control", False))
        self.detail_zeroed = bool(hparams.get("detail_zeroed", hparams.get("detail_zeroed_control", False)))
        self.unsigned_detail_control = bool(hparams.get("unsigned_detail_control", False))
        self.generator = torch.Generator(device="cpu").manual_seed(self.seed)
        self.replay_generator = torch.Generator(device="cpu").manual_seed(self.seed + 3)
        self.freqs = []
        self.texture_ready = True
        self.bootstrap_diagnostics = {"status": "not_applicable", "patches": 0, "valid_patches": 0, "mean_eigenvalue": 0.0, "cluster_counts": [], "class_counts": {}}
        self.readout_diagnostics = {"effective_ranks": [], "factorization_retries": 0, "factorizations": 0}
        if self.spatial:
            self.channels = int(spec.input_shape[0])
            color_dim = self.channels * 64
            edge_dim = 128
            texture_dim = 512
            for dim in (color_dim, edge_dim, texture_dim, color_dim + edge_dim + texture_dim):
                frequency = torch.randn(dim, 48, generator=self.generator) * math.sqrt(2.0)
                if not self.rgb:
                    self.freqs.append(frequency.to(self.device))
            sobel = torch.tensor([[-1.0, 0.0, 1.0], [-2.0, 0.0, 2.0], [-1.0, 0.0, 1.0]]).reshape(1, 1, 3, 3)
            self.sobel_x = sobel.to(self.device)
            self.sobel_y = sobel.transpose(2, 3).contiguous().to(self.device)
            filters = torch.randn(32, self.channels, 5, 5, generator=self.generator)
            filters = filters - filters.mean(dim=(1, 2, 3), keepdim=True)
            filters = filters / filters.flatten(1).norm(dim=1).clamp_min(1e-8).view(-1, 1, 1, 1)
            self.filters = filters.to(self.device)
            self.filter_bias = torch.zeros(32, device=self.device)
            if self.rgb:
                self.texture_ready = bool(hparams.get("random_texture_control", False))
                self.bootstrap_diagnostics["status"] = "random_control" if self.texture_ready else "pending"
                frequency_generator = torch.Generator(device="cpu").manual_seed(self.seed + 1)
                fourth_dim = color_dim + edge_dim + texture_dim if self.control else 512
                for dim in (color_dim, edge_dim, texture_dim, fourth_dim):
                    self.freqs.append((torch.randn(dim, 96, generator=frequency_generator) * math.sqrt(2.0)).to(self.device))
                pair_generator = torch.Generator(device="cpu").manual_seed(self.seed + 2)
                pairs = torch.triu_indices(32, 32, offset=1)
                selected = torch.randperm(pairs.shape[1], generator=pair_generator)[:32]
                self.pair_a = pairs[0, selected].to(self.device)
                self.pair_b = pairs[1, selected].to(self.device)
                self.branches = nn.ModuleList()
                self.owned_classes: list[list[int]] = []
                self.class_owner = [-1 for _ in range(self.num_classes)]
                self.active_branch = -1
                self.optimizer = None
                self.reservoir = [[] for _ in range(self.num_classes)]
                self.reservoir_seen = [0 for _ in range(self.num_classes)]
                self.router_coefficients = torch.zeros(0, 65, device=self.device)
        else:
            frequency = torch.randn(math.prod(spec.input_shape), 192, generator=self.generator)
            self.freqs.append((frequency * math.sqrt(2.0)).to(self.device))
        self.blocks = 4 if self.rgb else 1
        self.feat_dim = 192 if self.rgb else 384
        self.counts = torch.zeros(self.num_classes, device=self.device)
        self.sums = torch.zeros(self.num_classes, self.blocks, self.feat_dim, device=self.device)
        self.grams: dict[int, torch.Tensor] = {}
        self.weight = torch.zeros(self.blocks, self.feat_dim, self.num_classes, device=self.device)
        self.bias = torch.zeros(self.blocks, self.num_classes, device=self.device)
        self.seen_mask = torch.zeros(self.num_classes, dtype=torch.bool, device=self.device)
        self.gaussian_blocks = []
        self.updates = 0
        self.dirty = False

    def _bootstrap(self, x: torch.Tensor) -> None:
        self.texture_ready = True
        if x.shape[0] == 0 or x.shape[2] < 5 or x.shape[3] < 5:
            self.bootstrap_diagnostics["status"] = "image_too_small"
            return
        patches = F.unfold(x, kernel_size=5, stride=2).transpose(1, 2).reshape(-1, self.channels * 25)
        if patches.shape[0] > 2048:
            indices = torch.randperm(patches.shape[0], generator=self.generator)[:2048]
            patches = patches[indices.to(patches.device)]
        self.bootstrap_diagnostics["patches"] = int(patches.shape[0])
        patches = patches.to(device="cpu", dtype=torch.float64)
        mean = patches.mean(dim=0)
        centered = patches - mean
        covariance = centered.T @ centered / float(patches.shape[0])
        eigenvalues, eigenvectors = torch.linalg.eigh(covariance)
        mean_eigenvalue = float(eigenvalues.mean().item())
        self.bootstrap_diagnostics["mean_eigenvalue"] = mean_eigenvalue
        if mean_eigenvalue <= 1e-12:
            self.bootstrap_diagnostics["status"] = "degenerate_covariance"
            return
        eigenvalues = eigenvalues.clamp_min(0.1 * mean_eigenvalue)
        whitening = (eigenvectors * eigenvalues.rsqrt().reshape(1, -1)) @ eigenvectors.T
        whitened = centered @ whitening
        norms = whitened.norm(dim=1)
        valid = torch.nonzero(norms > 1e-12, as_tuple=False).reshape(-1)
        self.bootstrap_diagnostics["valid_patches"] = int(valid.numel())
        if valid.numel() < 32:
            self.bootstrap_diagnostics["status"] = "insufficient_valid_patches"
            return
        whitened = whitened[valid] / norms[valid].reshape(-1, 1)
        initial = torch.randperm(whitened.shape[0], generator=self.generator)[:32]
        centroids = whitened[initial].clone()
        for _ in range(6):
            assignments = (whitened @ centroids.T).argmax(dim=1)
            sums = torch.zeros_like(centroids)
            sums.index_add_(0, assignments, whitened)
            counts = torch.bincount(assignments, minlength=32)
            random_dirs = torch.randn(centroids.shape, generator=self.generator, dtype=centroids.dtype)
            centroids = torch.where((counts >= 4).reshape(-1, 1), F.normalize(sums, dim=1), F.normalize(random_dirs, dim=1))
        self.bootstrap_diagnostics["cluster_counts"] = counts.tolist()
        self.bootstrap_diagnostics["status"] = "fitted"
        kernels = centroids @ whitening.T
        self.filters = kernels.reshape(32, self.channels, 5, 5).to(device=self.device, dtype=torch.float32)
        self.filter_bias = (-(kernels @ mean)).to(device=self.device, dtype=torch.float32)

    def _features(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor | None]:
        features, grid, _ = self._all_features(x)
        return features, grid

    def _all_features(self, x: torch.Tensor):
        n = x.shape[0]
        if not self.spatial:
            flat = F.normalize(x.reshape(n, -1), dim=1, eps=1e-8)
            projected = flat @ self.freqs[0]
            return (torch.cat((projected.cos(), projected.sin()), dim=1) / math.sqrt(192.0)).unsqueeze(1), None, None
        color_grid = F.adaptive_avg_pool2d(x, (8, 8))
        color = F.normalize(color_grid.reshape(n, -1), dim=1, eps=1e-8)
        gray = x.mean(dim=1, keepdim=True)
        gx = F.conv2d(gray, self.sobel_x, padding=1)
        gy = F.conv2d(gray, self.sobel_y, padding=1)
        magnitude = torch.sqrt(gx.square() + gy.square() + 1e-12)
        position = torch.remainder(torch.atan2(gy, gx), math.pi) * (8.0 / math.pi)
        lower = torch.floor(position)
        fraction = position - lower
        indices = lower.long().remainder(8)
        bins = []
        for k in range(8):
            low = (indices == k).to(x.dtype) * (1.0 - fraction)
            high = (indices == ((k - 1) % 8)).to(x.dtype) * fraction
            bins.append(magnitude * (low + high))
        orientations = torch.cat(bins, dim=1)
        edge = F.normalize(F.adaptive_avg_pool2d(orientations, (4, 4)).reshape(n, -1), dim=1, eps=1e-8)
        response = F.conv2d(x, self.filters, self.filter_bias, padding=2)
        response = F.relu(response) if self.channels == 3 else response.abs()
        pooled = F.adaptive_avg_pool2d(response, (4, 4))
        texture = F.normalize(pooled.reshape(n, -1), dim=1, eps=1e-8)
        joint = torch.cat((color, edge, texture), dim=1) / math.sqrt(3.0)
        if self.rgb and not self.control:
            products = response[:, self.pair_a] * response[:, self.pair_b]
            covariance = F.adaptive_avg_pool2d(products, (4, 4)) - pooled[:, self.pair_a] * pooled[:, self.pair_b]
            covariance = covariance.reshape(n, -1)
            fourth = F.normalize(covariance.sign() * covariance.abs().sqrt(), dim=1, eps=1e-8)
        else:
            fourth = joint
        vector = None
        if self.rgb and self.joint_readout != 'parent':
            vector = torch.cat((color, edge, texture, fourth), dim=1).float() / 2.0
        blocks = []
        for view, frequency in zip((color, edge, texture, fourth), self.freqs):
            projected = view @ frequency
            blocks.append(torch.cat((projected.cos(), projected.sin()), dim=1))
        if self.rgb:
            grid = torch.cat((color_grid, F.adaptive_avg_pool2d(orientations, (8, 8)), F.adaptive_avg_pool2d(response, (8, 8))), dim=1)
            return torch.stack(blocks, dim=1) / math.sqrt(96.0), grid, vector
        return (torch.cat(blocks, dim=1) / (2.0 * math.sqrt(48.0))).unsqueeze(1), None, None

    def _refresh_rgb(self, indices: torch.Tensor) -> None:
        labels = indices.tolist()
        k = len(labels)
        counts = self.counts[indices].to(dtype=torch.float64)
        all_means = self.sums[indices].to(dtype=torch.float64) / counts[:, None, None]
        cached = []
        ranks = []
        for block in range(self.blocks):
            means = all_means[:, block]
            grand = means.mean(dim=0)
            pooled = torch.zeros(self.feat_dim, self.feat_dim, dtype=torch.float64, device=self.device)
            for start in range(0, k, 16):
                end = min(start + 16, k)
                moments = torch.stack([self.grams[label][block] for label in labels[start:end]]).to(dtype=torch.float64)
                moments = moments / counts[start:end, None, None]
                chunk_means = means[start:end]
                pooled += (moments - chunk_means.unsqueeze(2) * chunk_means.unsqueeze(1)).sum(dim=0) / k
            pooled = (pooled + pooled.T) * 0.5
            jitter = (0.1 * pooled.diagonal().sum() / self.feat_dim).clamp_min(1e-6)
            eye = torch.eye(self.feat_dim, dtype=torch.float64, device=self.device)
            retries = 0
            while True:
                factor, info = torch.linalg.cholesky_ex(pooled + jitter * eye)
                if int(info.item()) == 0:
                    break
                jitter = jitter * 10.0
                retries += 1
            self.readout_diagnostics["factorizations"] += 1
            self.readout_diagnostics["factorization_retries"] += retries
            whitened_means = torch.linalg.solve_triangular(factor, (means - grand).T, upper=False)
            if k > 1:
                u, singular, _ = torch.linalg.svd(whitened_means, full_matrices=False)
                tolerance = singular[0] * max(whitened_means.shape) * torch.finfo(singular.dtype).eps
                rank = min(8, k - 1, int((singular > tolerance).sum().item()))
                u = u[:, :rank]
            else:
                rank = 0
                u = whitened_means[:, :0]
            ranks.append(rank)
            linear = torch.linalg.solve_triangular(factor.T, whitened_means, upper=True)
            intercept = -(grand @ linear) - 0.5 * whitened_means.square().sum(dim=0)
            if rank:
                projection = torch.linalg.solve_triangular(factor.T, u, upper=True)
                projected_means = (means - grand) @ projection
                small_eye = torch.eye(rank, dtype=torch.float64, device=self.device)
                corrections, logdets = [], []
                for start in range(0, k, 16):
                    end = min(start + 16, k)
                    if self.pooled_control:
                        covariance = small_eye.expand(end - start, -1, -1)
                    else:
                        moments = torch.stack([self.grams[label][block] for label in labels[start:end]]).to(dtype=torch.float64)
                        moments = moments / counts[start:end, None, None]
                        projected = projection.T.unsqueeze(0) @ moments @ projection.unsqueeze(0)
                        center = means[start:end] @ projection
                        covariance = 0.5 * small_eye + 0.5 * (projected - center.unsqueeze(2) * center.unsqueeze(1))
                        covariance = (covariance + covariance.transpose(1, 2)) * 0.5
                        covariance = torch.where(counts[start:end, None, None] < 2, small_eye, covariance)
                    values, vectors = torch.linalg.eigh(covariance)
                    values = values.clamp_min(1e-6)
                    inverse = (vectors * values.reciprocal().unsqueeze(1)) @ vectors.transpose(1, 2)
                    corrections.append(inverse - small_eye)
                    logdets.append(values.log().sum(dim=1))
                correction = torch.cat(corrections)
                logdet = torch.cat(logdets)
            else:
                projection = torch.zeros(self.feat_dim, 0, dtype=torch.float64, device=self.device)
                projected_means = torch.zeros(k, 0, dtype=torch.float64, device=self.device)
                correction = torch.zeros(k, 0, 0, dtype=torch.float64, device=self.device)
                logdet = torch.zeros(k, dtype=torch.float64, device=self.device)
            cached.append(tuple(t.to(dtype=torch.float32) for t in (linear, intercept, grand, projection, projected_means, correction, logdet)))
        self.gaussian_blocks = cached
        self.readout_diagnostics["effective_ranks"] = ranks

    def _refresh(self) -> None:
        seen = self.counts > 0
        indices = torch.nonzero(seen, as_tuple=False).reshape(-1)
        k = int(indices.numel())
        if k == 0:
            self.seen_mask = seen
            self.dirty = False
            return
        if self.rgb:
            self._refresh_rgb(indices)
            self.seen_mask = seen
            self.dirty = False
            return
        mean = torch.zeros(self.blocks, self.feat_dim, device=self.device)
        gram = torch.zeros(self.blocks, self.feat_dim, self.feat_dim, device=self.device)
        class_means = []
        for index in indices.tolist():
            class_mean = self.sums[index] / self.counts[index]
            class_means.append(class_mean)
            mean.add_(class_mean, alpha=1.0 / k)
            gram.add_(self.grams[index] / self.counts[index], alpha=1.0 / k)
        gram = gram - mean.unsqueeze(2) * mean.unsqueeze(1)
        gram = (gram + gram.transpose(1, 2)) * 0.5
        cross = torch.stack([(value - mean) / k for value in class_means], dim=2)
        matrix = gram.to(device="cpu", dtype=torch.float64)
        rhs = cross.to(device="cpu", dtype=torch.float64)
        penalty = (self.ridge_frac * matrix.diagonal(dim1=1, dim2=2).sum(dim=1) / self.feat_dim).clamp_min(1e-6)
        eye = torch.eye(self.feat_dim, dtype=torch.float64).unsqueeze(0)
        while True:
            factor, info = torch.linalg.cholesky_ex(matrix + penalty[:, None, None] * eye)
            if bool((info == 0).all().item()):
                break
            penalty = torch.where(info != 0, penalty * 10.0, penalty)
        fitted = torch.cholesky_solve(rhs, factor)
        intercept = 1.0 / k - torch.bmm(mean.to(device="cpu", dtype=torch.float64).unsqueeze(1), fitted).squeeze(1)
        self.weight.zero_()
        self.bias.zero_()
        self.weight[:, :, indices] = fitted.to(device=self.device, dtype=torch.float32)
        self.bias[:, indices] = intercept.to(device=self.device, dtype=torch.float32)
        self.seen_mask = seen
        self.dirty = False

    def _scores(self, features: torch.Tensor) -> torch.Tensor:
        if not self.rgb:
            return (torch.einsum("nbd,bdc->nbc", features, self.weight) + self.bias).mean(dim=1)
        indices = torch.nonzero(self.seen_mask, as_tuple=False).reshape(-1)
        scores = torch.zeros(features.shape[0], self.num_classes, device=self.device)
        total = torch.zeros(features.shape[0], indices.numel(), device=self.device)
        for block, values in enumerate(self.gaussian_blocks):
            linear, intercept, grand, projection, centers, correction, logdet = values
            z = features[:, block]
            block_scores = z @ linear + intercept
            if projection.shape[1] > 0:
                residual = ((z - grand) @ projection)[:, None, :] - centers[None, :, :]
                quadratic = torch.einsum("nkr,krs,nks->nk", residual, correction, residual)
                block_scores = block_scores - 0.5 * (quadratic + logdet)
            total += block_scores
        scores[:, indices] = total / self.blocks
        return scores

    def _offsets(self, features: torch.Tensor) -> torch.Tensor:
        scores = self._scores(features)
        if bool(self.seen_mask.any().item()):
            selected = scores[:, self.seen_mask]
            selected = selected - selected.mean(dim=1, keepdim=True)
            selected = selected / selected.square().mean(dim=1, keepdim=True).sqrt().clamp_min(1.0)
            scores[:, self.seen_mask] = selected
        return scores.detach()

    def _consolidated_offsets(self, features: torch.Tensor, vector: torch.Tensor | None) -> torch.Tensor:
        offsets = self._offsets(features)
        if vector is None or self.joint is None or not self.joint.current:
            return offsets
        shared, correction = self.joint.components(vector)
        labels = self.joint.cache['labels']
        scores = shared + correction
        scores = scores - scores.mean(dim=1, keepdim=True)
        scores = scores / scores.square().mean(dim=1, keepdim=True).sqrt().clamp_min(1.0)
        valid = torch.isfinite(scores).all(dim=1, keepdim=True)
        self.joint.diagnostics['nonfinite_scores'].add_((~valid).sum())
        original = offsets[:, labels]
        offsets[:, labels] = torch.where(valid, 0.5 * original + 0.5 * scores, original)
        return offsets

    def reservoir_bytes(self) -> int:
        if not self.rgb:
            return 0
        return sum(t.numel() * t.element_size() for records in self.reservoir for record in records for t in record)

    def _grid_inputs(self, grid: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        coarse = F.avg_pool2d(grid, kernel_size=2, stride=2)
        a = grid[..., 0::2, 0::2]
        b = grid[..., 0::2, 1::2]
        c = grid[..., 1::2, 0::2]
        d = grid[..., 1::2, 1::2]
        detail = torch.cat(((a - b + c - d) / 4.0, (a + b - c - d) / 4.0, (a - b - c + d) / 4.0), dim=1)
        if self.unsigned_detail_control:
            detail = detail.abs()
        if self.detail_zeroed:
            detail = torch.zeros_like(detail)
        return coarse, detail

    def _insert(self, grid: torch.Tensor, features: torch.Tensor, y: torch.Tensor, vector: torch.Tensor | None = None) -> None:
        if vector is not None:
            vector = vector.detach().to(device='cpu', dtype=torch.float16)
        grid = grid.detach().to("cpu")
        features = features.detach().to(device="cpu", dtype=torch.float16)
        for i, label in enumerate(y.tolist()):
            self.reservoir_seen[label] += 1
            seen = self.reservoir_seen[label]
            if len(self.reservoir[label]) < 32:
                slot = len(self.reservoir[label])
            else:
                slot = int(torch.randint(seen, (1,), generator=self.replay_generator).item())
                if slot >= 32:
                    continue
            scale = (grid[i].abs().amax(dim=(1, 2), keepdim=True) / 127.0).clamp_min(1e-6).to(torch.float16)
            quantized = (grid[i] / scale.float()).round().clamp(-127, 127).to(torch.int8)
            record = (quantized, scale, features[i].clone())
            if vector is not None:
                record = record + (vector[i].clone(),)
            if slot == len(self.reservoir[label]):
                self.reservoir[label].append(record)
            else:
                self.reservoir[label][slot] = record

    def _admit_classes(self, y: torch.Tensor) -> None:
        new_classes = [label for label in torch.unique(y).tolist() if self.class_owner[label] < 0]
        if not new_classes:
            return
        if self.active_branch < 0:
            index = len(self.branches)
            with torch.random.fork_rng(devices=[]):
                torch.random.default_generator.manual_seed(self.seed + 4 + index)
                branch = SpatialBranch(self.num_classes)
            branch = branch.to(self.device)
            if bool(self.hparams.get("freeze_spatial_mixer", False)):
                for parameter in branch.mixer.parameters():
                    parameter.requires_grad_(False)
                for parameter in branch.detail.parameters():
                    parameter.requires_grad_(False)
                for parameter in branch.detail_gate.parameters():
                    parameter.requires_grad_(False)
            self.branches.append(branch)
            self.owned_classes.append([])
            self.router_coefficients = torch.cat((self.router_coefficients, torch.zeros(1, 65, device=self.device)))
            self.active_branch = index
            self.optimizer = torch.optim.AdamW(branch.parameters(), lr=0.001)
        for label in new_classes:
            self.class_owner[label] = self.active_branch
            self.owned_classes[self.active_branch].append(label)

    def _router_inputs(self, grid: torch.Tensor, offsets: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, list[torch.Tensor]]:
        coarse, detail = self._grid_inputs(grid)
        embeddings, bases, outputs = [], [], []
        for branch, classes in zip(self.branches, self.owned_classes):
            embedding = branch(coarse, detail)
            normalized = F.normalize(embedding, dim=1, eps=1e-8)
            embeddings.append(torch.cat((normalized, torch.ones(normalized.shape[0], 1, device=self.device)), dim=1))
            bases.append(torch.logsumexp(offsets[:, classes], dim=1))
            outputs.append(branch.output(embedding)[:, classes])
        return torch.stack(embeddings, dim=1), torch.stack(bases, dim=1), outputs

    def _fit_router(self) -> None:
        group_count = len(self.branches)
        self.router_coefficients = torch.zeros(group_count, 65, device=self.device)
        represented = [c for c in range(self.num_classes) if self.reservoir[c]]
        groups = {self.class_owner[c] for c in represented}
        if len(groups) < 2:
            return
        grids, features, targets, weights, vectors = [], [], [], [], []
        for c in represented:
            records = self.reservoir[c][:16]
            for record in records:
                quantized, scale, feature = record[:3]
                if len(record) == 4:
                    vectors.append(record[3])
                grids.append(quantized.float() * scale.float())
                features.append(feature.float())
                targets.append(self.class_owner[c])
                weights.append(1.0 / (len(represented) * len(records)))
        embeddings, bases = [], []
        with torch.no_grad():
            for start in range(0, len(grids), 128):
                grid = torch.stack(grids[start:start + 128]).to(self.device)
                feature = torch.stack(features[start:start + 128]).to(self.device)
                vector = torch.stack(vectors[start:start + 128]).to(self.device, dtype=torch.float32) if vectors else None
                z, base, _ = self._router_inputs(grid, self._consolidated_offsets(feature, vector))
                embeddings.append(z)
                bases.append(base)
            z = torch.cat(embeddings).detach()
            base = torch.cat(bases).detach()
        target = torch.tensor(targets, dtype=torch.long, device=self.device)
        sample_weight = torch.tensor(weights, dtype=torch.float32, device=self.device)
        coefficients = nn.Parameter(torch.zeros(group_count, 65, device=self.device))
        optimizer = torch.optim.LBFGS([coefficients], max_iter=25, max_eval=25)

        def closure() -> torch.Tensor:
            optimizer.zero_grad()
            logits = base + (z * coefficients.unsqueeze(0)).sum(dim=2)
            loss = (F.cross_entropy(logits, target, reduction="none") * sample_weight).sum()
            loss = loss + 0.005 * coefficients.square().sum()
            loss.backward()
            return loss

        try:
            optimizer.step(closure)
            with torch.no_grad():
                logits = base + (z * coefficients.unsqueeze(0)).sum(dim=2)
                objective = (F.cross_entropy(logits, target, reduction="none") * sample_weight).sum()
                objective = objective + 0.005 * coefficients.square().sum()
                if bool(torch.isfinite(coefficients).all().item()) and bool(torch.isfinite(objective).item()):
                    self.router_coefficients = coefficients.detach().clone()
        except RuntimeError:
            pass

    def on_task_start(self, task_id: int) -> None:
        if self.rgb:
            self.active_branch = -1
            self.optimizer = None

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        x = x.to(device=self.device, dtype=torch.float32).reshape(-1, *self.spec.input_shape)
        y = y.to(device=self.device, dtype=torch.long).reshape(-1)
        if x.shape[0] == 0:
            return 0.0
        with torch.no_grad():
            if self.rgb and not self.texture_ready:
                labels, counts = torch.unique(y, return_counts=True)
                self.bootstrap_diagnostics["class_counts"] = dict(zip(labels.tolist(), counts.tolist()))
                self._bootstrap(x)
            features, grid = self._features(x)
            if self.rgb:
                offsets = self._offsets(features)
            else:
                scores = self._scores(features)
                target = F.one_hot(y, self.num_classes).to(scores.dtype)
                loss = float((scores - target).square().mean().item())
        if self.rgb:
            self._admit_classes(y)
            loss = 0.0
            if self.active_branch >= 0:
                classes = self.owned_classes[self.active_branch]
                mapping = torch.full((self.num_classes,), -1, dtype=torch.long, device=self.device)
                mapping[classes] = torch.arange(len(classes), device=self.device)
                local = mapping[y]
                selected = local >= 0
                if bool(selected.any().item()):
                    coarse, detail = self._grid_inputs(grid[selected])
                    branch = self.branches[self.active_branch]
                    embedding = branch(coarse, detail)
                    output = branch.output(embedding)[:, classes]
                    logits = offsets[selected][:, classes] + 2.0 * torch.tanh(output)
                    objective = F.cross_entropy(logits, local[selected])
                    self.optimizer.zero_grad()
                    objective.backward()
                    self.optimizer.step()
                    loss = float(objective.detach().item())
            self._insert(grid, features, y)
        with torch.no_grad():
            for label in torch.unique(y).tolist():
                selected = features[y == label]
                if label not in self.grams:
                    self.grams[label] = torch.zeros(self.blocks, self.feat_dim, self.feat_dim, device=self.device)
                self.counts[label] += selected.shape[0]
                self.sums[label] += selected.sum(dim=0)
                self.grams[label].add_(torch.einsum("nbd,nbe->bde", selected, selected))
            self.updates += 1
            self.dirty = True
            if self.updates % self.refresh_every == 0:
                self._refresh()
        return loss

    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:
        if self.dirty:
            self._refresh()
        x = x.to(device=self.device, dtype=torch.float32).reshape(-1, *self.spec.input_shape)
        if x.shape[0] == 0 or not bool(self.seen_mask.any().item()):
            return torch.zeros(x.shape[0], self.num_classes, device=self.device)
        with torch.no_grad():
            features, grid, vector = self._all_features(x)
            if not self.rgb:
                return self._scores(features).masked_fill(~self.seen_mask.reshape(1, -1), -1.0e4)
            offsets = self._consolidated_offsets(features, vector)
            z, base, outputs = self._router_inputs(grid, offsets)
            router = base + (z * self.router_coefficients.unsqueeze(0)).sum(dim=2)
            group_log_probs = F.log_softmax(router, dim=1)
            scores = torch.full((x.shape[0], self.num_classes), -1.0e4, device=self.device)
            for group, classes in enumerate(self.owned_classes):
                local = offsets[:, classes] + 2.0 * torch.tanh(outputs[group])
                scores[:, classes] = group_log_probs[:, group, None] + F.log_softmax(local, dim=1)
            return scores.masked_fill(~self.seen_mask.reshape(1, -1), -1.0e4)

    def on_task_end(self, task_id: int) -> None:
        if self.dirty:
            self._refresh()
        if self.rgb:
            if self.active_branch >= 0:
                for parameter in self.branches[self.active_branch].parameters():
                    parameter.requires_grad_(False)
                self.active_branch = -1
                self.optimizer = None
            if self.joint is not None:
                self.joint.fit(self.seen_mask)
            if self.branches:
                self._fit_router()


class ChannelShift(nn.Module):
    def __init__(self, identity: bool = False) -> None:
        super().__init__()
        offsets = [(0, 0)] * 4 + [(-2, 0), (2, 0), (0, -2), (0, 2)]
        indices = []
        for channel in range(16):
            source = 2 * (channel % 8) + channel // 8
            dy, dx = (0, 0) if identity else offsets[channel % 8]
            for row in range(4):
                for col in range(4):
                    y, x = row + dy, col + dx
                    indices.append(source * 16 + y * 4 + x if 0 <= y < 4 and 0 <= x < 4 else 256)
        self.register_buffer('indices', torch.tensor(indices, dtype=torch.long))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        flat = x.reshape(x.shape[0], 256)
        padded = torch.cat((flat, flat.new_zeros((flat.shape[0], 1))), dim=1)
        return padded[:, self.indices].reshape(-1, 16, 4, 4)


class BasisGroupedConv(nn.Module):
    def __init__(self, core: nn.Conv2d, seed: int, random_basis: bool) -> None:
        super().__init__()
        self.core = core
        self.coefficients = nn.Parameter(torch.zeros(16, 2, 4))
        if random_basis:
            generator = torch.Generator(device='cpu').manual_seed(seed)
            samples = torch.randn(9, 4, generator=generator)
            basis = torch.linalg.qr(samples, mode='reduced').Q.T.reshape(4, 3, 3)
        else:
            coordinates = torch.tensor([-1.0, 0.0, 1.0])
            horizontal = coordinates.repeat(3, 1)
            center = -torch.ones(3, 3)
            center[1, 1] = 8.0
            basis = torch.stack((torch.ones(3, 3), horizontal, horizontal.T, center))
            basis = basis / basis.flatten(1).norm(dim=1).view(-1, 1, 1)
        self.register_buffer('basis', basis)

    def materialized_weight(self) -> torch.Tensor:
        return self.core.weight + torch.einsum('oib,bhw->oihw', self.coefficients, self.basis)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.conv2d(x, self.materialized_weight(), padding=1, groups=8)


class LocalEvidenceHead(nn.Linear):
    def __init__(self, num_classes: int, seed: int = 0) -> None:
        super().__init__(64, num_classes)
        self.mean_pooling_control = False
        self.linear_descriptor_control = False
        generator = torch.Generator(device='cpu').manual_seed(seed)
        basis = torch.linalg.qr(torch.randn(16, 8, generator=generator), mode='reduced').Q
        self.u = nn.Parameter(basis[:, :4].clone())
        self.v = nn.Parameter(basis[:, 4:].clone())
        self.correlation_coefficients = nn.Parameter(torch.zeros(num_classes, 4, 4))

    def forward(self, activation: torch.Tensor, classes: list[int], return_descriptor: bool = False):
        cells = activation.reshape(activation.shape[0], 16, 2, 2, 2, 2)
        cells = cells.permute(0, 1, 2, 4, 3, 5).reshape(activation.shape[0], 16, 2, 2, 4)
        weights = self.weight[classes].reshape(len(classes), 16, 2, 2)
        values = torch.einsum('ncrsj,kcrs->nkrsj', cells, weights)
        mean = values.mean(dim=-1)
        correction = 0.125 * (torch.logsumexp((values - mean.unsqueeze(-1)) / 0.25, dim=-1) - math.log(4.0))
        if self.mean_pooling_control:
            correction = torch.zeros_like(correction)
        scores = (mean + correction).sum(dim=(-1, -2)) + self.bias[classes]
        projected_u = torch.einsum('ncrsj,cp->nrsjp', cells, self.u)
        projected_v = torch.einsum('ncrsj,cp->nrsjp', cells, self.v)
        mean_u = projected_u.mean(dim=3, keepdim=True)
        mean_v = projected_v.mean(dim=3, keepdim=True)
        if self.linear_descriptor_control:
            descriptor = (mean_u.squeeze(3) + mean_v.squeeze(3)) / math.sqrt(2.0)
        else:
            centered_u = projected_u - mean_u
            centered_v = projected_v - mean_v
            covariance = (centered_u * centered_v).mean(dim=3)
            variance_u = centered_u.square().mean(dim=3)
            variance_v = centered_v.square().mean(dim=3)
            descriptor = covariance / torch.sqrt((variance_u + 0.05) * (variance_v + 0.05))
        descriptor = descriptor.reshape(activation.shape[0], 4, 4)
        scores = scores + torch.einsum('nqp,kqp->nk', descriptor, self.correlation_coefficients[classes])
        correction = correction.sum(dim=(-1, -2))
        if return_descriptor:
            return scores, correction, descriptor.flatten(1)
        return scores, correction


class LocalEvidenceBranch(SpatialBranch):
    def __init__(self, num_classes: int, original_depthwise: bool = False, head_seed: int = 0, identity_shift: bool = False) -> None:
        super().__init__(num_classes)
        if not original_depthwise:
            self.mixer[3] = nn.Conv2d(16, 16, 3, padding=1, groups=8, bias=False)
            self.mixer[4] = nn.Sequential(ChannelShift(identity_shift), nn.Conv2d(16, 16, 1, groups=2, bias=True))
        else:
            self.mixer[4] = nn.Sequential(ChannelShift(identity_shift), self.mixer[4])
        original = self.output
        self.output = LocalEvidenceHead(num_classes, head_seed)
        with torch.no_grad():
            self.output.weight.copy_(original.weight)
            self.output.bias.copy_(original.bias)

    def forward(self, coarse: torch.Tensor, detail: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        projected = self.mixer[0](coarse)
        residual = self.detail(detail)
        gain = 1.0 + torch.tanh(self.detail_gate(coarse))
        projected = torch.cat((projected[:, :4] + gain * residual, projected[:, 4:]), dim=1)
        for layer in list(self.mixer)[1:-2]:
            projected = layer(projected)
        return projected, F.adaptive_avg_pool2d(projected, (2, 2)).flatten(1)


class CandidateLearner(_SpatialLearner):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        self._fitting_router = False
        self.auxiliary_rival_mode = hparams.get('auxiliary_rival_mode', 'near')
        if self.auxiliary_rival_mode not in ('near', 'random', 'off'):
            raise ValueError('Unknown auxiliary_rival_mode')
        self.auxiliary_snapshot = None
        self.auxiliary_snapshot_history = []
        self.auxiliary_weight = float(hparams.get('auxiliary_weight', 0.25))
        self.auxiliary_fit = hparams.get('auxiliary_fit', 'offset_softmax')
        if self.auxiliary_fit not in ('offset_softmax', 'blind_softmax', 'parent_ridge'):
            raise ValueError('Unknown auxiliary_fit')
        self.correlation_ridge = not bool(hparams.get('mean_only_ridge_control', False))
        self.auxiliary_diagnostics = {'arm': self.auxiliary_fit, 'batches': 0, 'eligible_batches': 0, 'successful_batches': 0, 'fallbacks': 0, 'varying_offset_batches': 0, 'heldout_queries': 0, 'heldout_ce_sum': 0.0, 'heldout_offset_ce_sum': 0.0, 'first_gradient_norms': {}}
        self.pooling_diagnostics = {
            'outputs': torch.zeros((), dtype=torch.int64, device=self.device),
            'correction_abs_sum': torch.zeros((), dtype=torch.float64, device=self.device),
            'saturated_outputs': torch.zeros((), dtype=torch.int64, device=self.device),
        }

    def report_pooling_diagnostics(self) -> dict:
        outputs = int(self.pooling_diagnostics['outputs'].item())
        correction = float(self.pooling_diagnostics['correction_abs_sum'].item())
        saturated = int(self.pooling_diagnostics['saturated_outputs'].item())
        return {'outputs': outputs, 'correction_abs_sum': correction, 'correction_abs_mean': correction / outputs if outputs else 0.0, 'saturated_outputs': saturated, 'saturation_fraction': saturated / outputs if outputs else 0.0}

    def on_task_start(self, task_id: int) -> None:
        self.auxiliary_snapshot = None
        super().on_task_start(task_id)

    def _cross_fitted_loss(self, embedding: torch.Tensor, descriptor: torch.Tensor, local: torch.Tensor, offsets: torch.Tensor, classes: list[int], rival_scores: torch.Tensor | None = None) -> torch.Tensor | None:
        if self.auxiliary_fit == 'parent_ridge':
            return self._parent_cross_fitted_loss(embedding, descriptor, local, offsets, classes)
        fold_a, fold_b, eligible = [], [], []
        for label in range(len(classes)):
            rows = torch.nonzero(local == label, as_tuple=False).reshape(-1)
            if rows.numel() >= 2:
                eligible.append(label)
                fold_a.append(rows[::2])
                fold_b.append(rows[1::2])
        if len(eligible) < 2:
            self.auxiliary_diagnostics['batches'] += 1
            return None
        a, b = torch.cat(fold_a), torch.cat(fold_b)
        k = len(eligible)
        mapping = torch.full((len(classes),), -1, dtype=torch.long, device=self.device)
        mapping[eligible] = torch.arange(k, device=self.device)
        targets = mapping[local]
        eligible_classes = [classes[index] for index in eligible]
        base = offsets.detach().float()[:, eligible_classes]
        if self.auxiliary_fit == 'offset_softmax' and rival_scores is not None:
            correction = rival_scores[:, eligible_classes].detach().float()
            correction = correction - correction.mean(dim=1, keepdim=True)
            correction = 0.5 * correction / correction.abs().amax(dim=1, keepdim=True).clamp_min(1.0)
            base = base + correction
        blocks = [embedding.float()]
        if self.correlation_ridge:
            blocks.append(descriptor.float())
        fits = []
        failed = False
        with torch.no_grad():
            try:
                for support in (a, b):
                    labels = targets[support]
                    counts = torch.bincount(labels, minlength=k).float()
                    weights = counts[labels].reciprocal() / k
                    means, scales, normalized = [], [], []
                    for block in blocks:
                        values = block.detach()[support]
                        mean = (values * weights[:, None]).sum(dim=0)
                        centered = values - mean
                        scale = (weights * centered.square().sum(dim=1)).sum().sqrt().clamp_min(1e-3)
                        means.append(mean)
                        scales.append(scale)
                        normalized.append(centered / scale)
                    design = torch.cat(normalized, dim=1) / math.sqrt(len(blocks))
                    root_weight = weights.sqrt().unsqueeze(1)
                    z = root_weight * design
                    one_hot = F.one_hot(labels, k).float()
                    support_base = base[support] if self.auxiliary_fit == 'offset_softmax' else torch.zeros_like(base[support])
                    dim = design.shape[1]
                    dual = support.numel() < dim
                    if dual:
                        matrix = 0.5 * (z @ z.T) + 0.1 * torch.eye(support.numel(), device=self.device)
                        state = torch.zeros(support.numel(), k, device=self.device)
                    else:
                        matrix = 0.5 * (z.T @ z) + 0.1 * torch.eye(dim, device=self.device)
                        state = torch.zeros(dim, k, device=self.device)
                    if not bool(torch.isfinite(matrix).all().item()) or not bool(torch.isfinite(support_base).all().item()):
                        failed = True
                        break
                    factor, info = torch.linalg.cholesky_ex(matrix)
                    if bool((info != 0).any().item()) or not bool(torch.isfinite(factor).all().item()):
                        failed = True
                        break
                    for _ in range(3):
                        coefficients = z.T @ state if dual else state
                        residual = root_weight * (one_hot - torch.softmax(support_base + design @ coefficients, dim=1))
                        rhs = residual - 0.1 * state if dual else z.T @ residual - 0.1 * state
                        state = state + torch.cholesky_solve(rhs, factor)
                    coefficients = z.T @ state if dual else state
                    if not bool(torch.isfinite(coefficients).all().item()):
                        failed = True
                        break
                    fits.append((means, scales, coefficients))
            except RuntimeError:
                failed = True
        if failed:
            self.auxiliary_diagnostics['fallbacks'] += 1
            return self._parent_cross_fitted_loss(embedding, descriptor, local, offsets, classes)
        total = embedding.new_zeros(())
        baseline = embedding.new_zeros(())
        for query, (means, scales, coefficients) in zip((b, a), fits):
            design = torch.cat([(block[query] - mean) / scale for block, mean, scale in zip(blocks, means, scales)], dim=1) / math.sqrt(len(blocks))
            logits = base[query] + design @ coefficients
            total = total + F.cross_entropy(logits, targets[query], reduction='sum')
            baseline = baseline + F.cross_entropy(base[query], targets[query], reduction='sum')
        if not bool(torch.isfinite(total).item()):
            self.auxiliary_diagnostics['fallbacks'] += 1
            return self._parent_cross_fitted_loss(embedding, descriptor, local, offsets, classes)
        self.auxiliary_diagnostics['batches'] += 1
        self.auxiliary_diagnostics['eligible_batches'] += 1
        self.auxiliary_diagnostics['successful_batches'] += 1
        self.auxiliary_diagnostics['softmax_successful_batches'] = self.auxiliary_diagnostics.get('softmax_successful_batches', 0) + 1
        if self.auxiliary_fit == 'offset_softmax' and rival_scores is not None:
            self.auxiliary_diagnostics['rival_batches'] = self.auxiliary_diagnostics.get('rival_batches', 0) + 1
            self.auxiliary_diagnostics['rival_varying_batches'] = self.auxiliary_diagnostics.get('rival_varying_batches', 0) + int(bool((correction.abs() > 1e-7).any().item()))
            self.auxiliary_diagnostics['rival_abs_sum'] = self.auxiliary_diagnostics.get('rival_abs_sum', 0.0) + float(correction.abs().sum().item())
            self.auxiliary_diagnostics['rival_values'] = self.auxiliary_diagnostics.get('rival_values', 0) + correction.numel()
        if bool(((base[torch.cat((a, b))] - base[torch.cat((a, b))][:, :1]).abs() > 1e-7).any().item()):
            self.auxiliary_diagnostics['varying_offset_batches'] += 1
        self.auxiliary_diagnostics['heldout_queries'] += a.numel() + b.numel()
        self.auxiliary_diagnostics['heldout_ce_sum'] += float(total.detach().item())
        self.auxiliary_diagnostics['heldout_offset_ce_sum'] += float(baseline.detach().item())
        return total / (a.numel() + b.numel())

    def _parent_cross_fitted_loss(self, embedding: torch.Tensor, descriptor: torch.Tensor, local: torch.Tensor, offsets: torch.Tensor, classes: list[int]) -> torch.Tensor | None:
        self.auxiliary_diagnostics['batches'] += 1
        fold_a, fold_b, eligible = [], [], []
        for label in range(len(classes)):
            rows = torch.nonzero(local == label, as_tuple=False).reshape(-1)
            if rows.numel() >= 2:
                eligible.append(label)
                fold_a.append(rows[::2])
                fold_b.append(rows[1::2])
        if len(eligible) < 2:
            return None
        self.auxiliary_diagnostics['eligible_batches'] += 1
        a, b = torch.cat(fold_a), torch.cat(fold_b)
        k = len(eligible)
        mapping = torch.full((len(classes),), -1, dtype=torch.long, device=self.device)
        mapping[eligible] = torch.arange(k, device=self.device)
        targets = mapping[local]
        blocks = [embedding.float()]
        if self.correlation_ridge:
            blocks.append(descriptor.float())
        fits = []
        with torch.no_grad():
            try:
                for support in (a, b):
                    labels = targets[support]
                    counts = torch.bincount(labels, minlength=k).float()
                    weights = counts[labels].reciprocal() / k
                    means, scales, normalized = [], [], []
                    for block in blocks:
                        values = block.detach()[support]
                        mean = (values * weights[:, None]).sum(dim=0)
                        centered = values - mean
                        scale = (weights * centered.square().sum(dim=1)).sum().sqrt().clamp_min(1e-3)
                        means.append(mean)
                        scales.append(scale)
                        normalized.append(centered / scale)
                    design = torch.cat(normalized, dim=1) / math.sqrt(len(blocks))
                    target = F.one_hot(labels, k).float() - 1.0 / k
                    root_weight = weights.sqrt().unsqueeze(1)
                    weighted = root_weight * design
                    weighted_target = root_weight * target
                    dim = design.shape[1]
                    dual = support.numel() < dim
                    if dual:
                        matrix = weighted @ weighted.T + 0.1 * torch.eye(support.numel(), device=self.device)
                        rhs = weighted_target
                    else:
                        matrix = weighted.T @ weighted + 0.1 * torch.eye(dim, device=self.device)
                        rhs = weighted.T @ weighted_target
                    if not bool(torch.isfinite(matrix).all().item()) or not bool(torch.isfinite(rhs).all().item()):
                        return None
                    factor, info = torch.linalg.cholesky_ex(matrix)
                    if bool((info != 0).any().item()):
                        return None
                    coefficients = torch.cholesky_solve(rhs, factor)
                    if dual:
                        coefficients = weighted.T @ coefficients
                    if not bool(torch.isfinite(coefficients).all().item()):
                        return None
                    fits.append((means, scales, coefficients))
            except RuntimeError:
                return None
        eligible_classes = [classes[index] for index in eligible]
        total = embedding.new_zeros(())
        for query, (means, scales, coefficients) in zip((b, a), fits):
            design = torch.cat([(block[query] - mean) / scale for block, mean, scale in zip(blocks, means, scales)], dim=1) / math.sqrt(len(blocks))
            logits = offsets[query][:, eligible_classes] + 2.0 * torch.tanh(design @ coefficients)
            total = total + F.cross_entropy(logits, targets[query], reduction='sum')
        if not bool(torch.isfinite(total).item()):
            return None
        self.auxiliary_diagnostics['successful_batches'] += 1
        self.auxiliary_diagnostics['ridge_successful_batches'] = self.auxiliary_diagnostics.get('ridge_successful_batches', 0) + 1
        if self.auxiliary_fit != 'parent_ridge':
            self.auxiliary_diagnostics['ridge_fallback_successful_batches'] = self.auxiliary_diagnostics.get('ridge_fallback_successful_batches', 0) + 1
        return total / (a.numel() + b.numel())

    def _admit_classes(self, y: torch.Tensor) -> None:
        new_classes = [label for label in torch.unique(y).tolist() if self.class_owner[label] < 0]
        if not new_classes:
            return
        if self.active_branch < 0:
            index = len(self.branches)
            with torch.random.fork_rng(devices=[]):
                torch.random.default_generator.manual_seed(self.seed + 4 + index)
                branch = LocalEvidenceBranch(self.num_classes, original_depthwise=bool(self.hparams.get('original_depthwise_control', False)), head_seed=self.seed + 2000 + index, identity_shift=bool(self.hparams.get('identity_shift_control', False)))
            if not bool(self.hparams.get('original_depthwise_control', False)):
                branch.mixer[3] = BasisGroupedConv(branch.mixer[3], self.seed + 1000 + index, bool(self.hparams.get('random_basis_control', False)))
            branch = branch.to(self.device)
            branch.output.mean_pooling_control = bool(self.hparams.get('mean_pooling_control', False))
            branch.output.linear_descriptor_control = bool(self.hparams.get('linear_descriptor_control', False))
            if bool(self.hparams.get('freeze_spatial_mixer', False)):
                for module in (branch.mixer, branch.detail, branch.detail_gate):
                    for parameter in module.parameters():
                        parameter.requires_grad_(False)
            self.branches.append(branch)
            self.owned_classes.append([])
            self.router_coefficients = torch.cat((self.router_coefficients, torch.zeros(1, 65, device=self.device)))
            self.active_branch = index
            self.optimizer = torch.optim.AdamW(branch.parameters(), lr=0.001)
        for label in new_classes:
            self.class_owner[label] = self.active_branch
            self.owned_classes[self.active_branch].append(label)

    def _specialist_scores(self, branch: LocalEvidenceBranch, activation: torch.Tensor, classes: list[int], return_descriptor: bool = False):
        result = branch.output(activation, classes, return_descriptor)
        scores, correction = result[:2]
        with torch.no_grad():
            self.pooling_diagnostics['outputs'].add_(scores.numel())
            self.pooling_diagnostics['correction_abs_sum'].add_(correction.detach().abs().sum(dtype=torch.float64))
            self.pooling_diagnostics['saturated_outputs'].add_((scores.detach().abs() >= 2.0).sum())
        return (scores, result[2]) if return_descriptor else scores

    def _router_inputs(self, grid: torch.Tensor, offsets: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, list[torch.Tensor]]:
        coarse, detail = self._grid_inputs(grid)
        embeddings, bases, outputs = [], [], []
        for branch, classes in zip(self.branches, self.owned_classes):
            activation, embedding = branch(coarse, detail)
            normalized = F.normalize(embedding, dim=1, eps=1e-8)
            embeddings.append(torch.cat((normalized, torch.ones(normalized.shape[0], 1, device=self.device)), dim=1))
            bases.append(torch.logsumexp(offsets[:, classes], dim=1))
            if not self._fitting_router:
                outputs.append(self._specialist_scores(branch, activation, classes))
        return torch.stack(embeddings, dim=1), torch.stack(bases, dim=1), outputs

    def _fit_router(self) -> None:
        self._fitting_router = True
        try:
            super()._fit_router()
        finally:
            self._fitting_router = False

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        if not self.rgb:
            return super().train_step(x, y, task_id)
        x = x.to(device=self.device, dtype=torch.float32).reshape(-1, *self.spec.input_shape)
        y = y.to(device=self.device, dtype=torch.long).reshape(-1)
        if x.shape[0] == 0:
            return 0.0
        with torch.no_grad():
            if not self.texture_ready:
                labels, counts = torch.unique(y, return_counts=True)
                self.bootstrap_diagnostics['class_counts'] = dict(zip(labels.tolist(), counts.tolist()))
                self._bootstrap(x)
            features, grid, vector = self._all_features(x)
            offsets = self._offsets(features)
        self._admit_classes(y)
        loss = 0.0
        if self.active_branch >= 0:
            classes = self.owned_classes[self.active_branch]
            mapping = torch.full((self.num_classes,), -1, dtype=torch.long, device=self.device)
            mapping[classes] = torch.arange(len(classes), device=self.device)
            local = mapping[y]
            selected = local >= 0
            if bool(selected.any().item()):
                coarse, detail = self._grid_inputs(grid[selected])
                branch = self.branches[self.active_branch]
                activation, embedding = branch(coarse, detail)
                output, descriptor = self._specialist_scores(branch, activation, classes, True)
                logits = offsets[selected][:, classes] + 2.0 * torch.tanh(output)
                objective = F.cross_entropy(logits, local[selected])
                if self.auxiliary_weight != 0.0:
                    rival_scores = None
                    if self.auxiliary_snapshot is not None and vector is not None and self.auxiliary_fit == 'offset_softmax':
                        eligible = [classes[i] for i in range(len(classes)) if int((local[selected] == i).sum().item()) >= 2]
                        if len(eligible) >= 2:
                            values = JointDiscriminant.auxiliary_scores(self.auxiliary_snapshot, vector[selected], eligible)
                            if values is not None:
                                rival_scores = offsets[selected].new_zeros(offsets[selected].shape)
                                rival_scores[:, eligible] = values
                    auxiliary = self._cross_fitted_loss(embedding, descriptor, local[selected], offsets[selected], classes, rival_scores)
                    if auxiliary is not None:
                        if task_id not in self.auxiliary_diagnostics['first_gradient_norms'] and auxiliary.requires_grad:
                            gradients = torch.autograd.grad(auxiliary, (branch.output.u, branch.output.v), retain_graph=True, allow_unused=True)
                            self.auxiliary_diagnostics['first_gradient_norms'][task_id] = [float(g.norm().item()) if g is not None else 0.0 for g in gradients]
                        objective = objective + self.auxiliary_weight * auxiliary
                self.optimizer.zero_grad()
                objective.backward()
                self.optimizer.step()
                loss = float(objective.detach().item())
        self._insert(grid, features, y, vector)
        with torch.no_grad():
            if vector is not None:
                if self.joint is None:
                    self.joint = JointDiscriminant(vector.shape[1], self.num_classes, self.device, self.seed, self.joint_readout)
                self.joint.update(vector, y)
            for label in torch.unique(y).tolist():
                selected_features = features[y == label]
                if label not in self.grams:
                    self.grams[label] = torch.zeros(self.blocks, self.feat_dim, self.feat_dim, device=self.device)
                self.counts[label] += selected_features.shape[0]
                self.sums[label] += selected_features.sum(dim=0)
                self.grams[label].add_(torch.einsum('nbd,nbe->bde', selected_features, selected_features))
            self.updates += 1
            self.dirty = True
            if self.updates % self.refresh_every == 0:
                self._refresh()
                self.auxiliary_snapshot = None
                if self.joint is not None and not self.pooled_control and self.auxiliary_rival_mode != 'off' and self.auxiliary_fit == 'offset_softmax':
                    self.auxiliary_snapshot = self.joint.auxiliary_snapshot(self.class_owner, self.active_branch, self.auxiliary_rival_mode)
                    self.auxiliary_snapshot_history.append({'task_id': task_id, 'update': self.updates, 'active': self.auxiliary_snapshot is not None, 'diagnostics': self.auxiliary_snapshot['diagnostics'] if self.auxiliary_snapshot is not None else None})
        return loss

    def on_task_end(self, task_id: int) -> None:
        self.auxiliary_snapshot = None
        if self.rgb and self.active_branch >= 0:
            branch = self.branches[self.active_branch]
            wrapped = branch.mixer[3]
            if isinstance(wrapped, BasisGroupedConv):
                with torch.no_grad():
                    wrapped.core.weight.copy_(wrapped.materialized_weight())
                branch.mixer[3] = wrapped.core
        super().on_task_end(task_id)
'''


# exp_0787 · cross layer routing
SOURCES['exp_0787'] = {}
SOURCES['exp_0787']['interface'] = r'''from abc import ABC, abstractmethod
from dataclasses import dataclass

import torch


@dataclass(frozen=True)
class TaskSpec:
    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


class BaseLearner(ABC):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        self.spec = spec
        self.hparams = dict(hparams)

    @abstractmethod
    def on_task_start(self, task_id: int) -> None: ...

    @abstractmethod
    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float: ...

    @abstractmethod
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor: ...

    @abstractmethod
    def on_task_end(self, task_id: int) -> None: ...
'''
SOURCES['exp_0787']['specialist'] = r'''import math
from copy import deepcopy

import torch
from torch import nn
from torch.nn import functional as F

from .interface import TaskSpec

BUDGET = 262144
HEAD_BYTES = 2 * (2 * 16 * 16 + 2 * 16) * 4
ALLOWANCE = 4096


def tensor_bytes(tensors) -> int:
    return sum(t.untyped_storage().nbytes() for t in tensors)


def module_bytes(module: nn.Module) -> int:
    return tensor_bytes(module.parameters()) + tensor_bytes(module.buffers())


def _stage(cin: int, cout: int, kernel: int = 3) -> nn.Sequential:
    return nn.Sequential(
        nn.Conv2d(cin, cout, kernel, padding=kernel // 2, bias=False),
        nn.BatchNorm2d(cout),
        nn.SiLU(),
    )


class ImageBody(nn.Module):
    def __init__(self, channels: int, widths: tuple[int, ...]) -> None:
        super().__init__()
        w, early, middle, late = widths
        self.first = _stage(channels, w)
        self.second = _stage(w, w)
        self.third = _stage(w, early)
        self.fourth = _stage(early, middle)
        self.fifth = _stage(middle, late, 1)
        self.pool = nn.AvgPool2d(2, ceil_mode=True)
        self.early_dim = early
        self.late_dim = late

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        x = self.first(x)
        x = self.pool(x + self.second(x))
        early = self.third(x)
        x = self.pool(early)
        x = self.pool(self.fourth(x))
        late = self.fifth(x)
        return early.mean((2, 3)), late.mean((2, 3))


class VectorBody(nn.Module):
    def __init__(self, size: int, width: int) -> None:
        super().__init__()
        self.size = size
        self.first = nn.Linear(size, width)
        self.second = nn.Linear(width, width)
        self.early_dim = width
        self.late_dim = width

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        x = x.flatten(1)
        if x.shape[1] != self.size:
            x = F.adaptive_avg_pool1d(x.unsqueeze(1), self.size).squeeze(1)
        early = F.silu(self.first(x))
        return early, F.silu(self.second(early))


def make_body(spec: TaskSpec, hidden_dim: int) -> nn.Module:
    size = math.prod(spec.input_shape)
    expected = max(1, math.ceil(spec.num_classes / spec.num_tasks))
    sample_bytes = (size + 1) // 2 + 20
    reserve = min(32768, 4 * sample_bytes)
    available = BUDGET - HEAD_BYTES - ALLOWANCE - reserve
    if len(spec.input_shape) == 3:
        channels = spec.input_shape[0]
        for factor in (1.0, 0.875, 0.75, 0.625, 0.5, 0.375, 0.25, 0.125):
            w = max(4, int(32 * factor))
            early = max(16, int(48 * factor))
            middle = max(8, int(64 * factor))
            late = max(16, int(96 * factor))
            conv = 9 * (channels * w + w * w + w * early + early * middle)
            conv += middle * late
            norm = 4 * (2 * w + early + middle + late)
            frozen = 2 * (conv + norm + (late + 1) * expected) + 40
            if frozen + 8 * expected <= available:
                return ImageBody(channels, (w, early, middle, late))
    # Very large flattened inputs are pooled before the first affine map.
    width = max(16, min(hidden_dim, 256))
    while width > 16:
        required = 2 * ((size + 1) * width + (width + 1) * (width + expected))
        if required + 8 * expected <= available:
            break
        width = max(16, width - 8)
    room = (available - expected * 8) // 2 - (width + 1) * (width + expected)
    return VectorBody(min(size, max(1, room // width - 1)), width)


class Specialist(nn.Module):
    def __init__(self, body: nn.Module, classes: int) -> None:
        super().__init__()
        self.body = body
        self.head = nn.Linear(body.late_dim, classes)

    def forward(self, x: torch.Tensor, count: int):
        early, late = self.body(x)
        logits = F.linear(late, self.head.weight[:count], self.head.bias[:count])
        return logits, early, late

    def compact(self, count: int) -> None:
        self.train(False)
        self.requires_grad_(False)
        self.zero_grad(set_to_none=True)
        self.head.weight = nn.Parameter(
            self.head.weight[:count].detach().clone(), requires_grad=False
        )
        self.head.bias = nn.Parameter(
            self.head.bias[:count].detach().clone(), requires_grad=False
        )
        self.head.out_features = count
        self.half()

    def frozen_size(self, count: int) -> int:
        total = sum(2 * p.numel() for p in self.body.parameters())
        for buf in self.body.buffers():
            total += buf.numel() * (2 if buf.is_floating_point() else buf.element_size())
        return total + 2 * count * (self.body.late_dim + 1)

    def evaluation_copy(self):
        # CPU convolution and normalization use temporary FP32 weights.
        if self.head.weight.device.type == 'cpu' and self.head.weight.dtype == torch.float16:
            return deepcopy(self).float().train(False)
        return self


def quantize(x: torch.Tensor):
    flat = x.float().flatten(1)
    low, high = torch.aminmax(flat, dim=1)
    scale = (high - low) / 15.0
    scale = torch.where(scale > 0, scale, torch.ones_like(scale))
    codes = ((flat - low[:, None]) / scale[:, None]).round().clamp_(0, 15)
    return codes.to(torch.uint8), low, scale


def router_input(x: torch.Tensor) -> torch.Tensor:
    codes, low, scale = quantize(x)
    return (codes.float() * scale[:, None] + low[:, None]).reshape_as(x)


def fingerprint_key(size: int, device: torch.device) -> torch.Tensor:
    generator = torch.Generator().manual_seed(118731)
    return torch.randint(
        -(2**62), 2**62, (size,), dtype=torch.int64, generator=generator
    ).to(device)


def fingerprints(x: torch.Tensor, key: torch.Tensor) -> torch.Tensor:
    bits = x.contiguous().view(torch.int32).flatten(1).long()
    bits = bits ^ (bits >> 16)
    bits = bits * 2246822519
    bits = bits ^ (bits >> 13)
    return (bits * key).sum(dim=1).cpu()


class Archive:
    def __init__(self, shape: tuple[int, ...], capacity: int, expected: int) -> None:
        self.shape = shape
        self.size = math.prod(shape)
        self.capacity = capacity
        self.expected = expected
        self.packed = torch.empty((0, (self.size + 1) // 2), dtype=torch.uint8)
        self.low = torch.empty(0, dtype=torch.float32)
        self.scale = torch.empty(0, dtype=torch.float32)
        self.hashes = torch.empty(0, dtype=torch.int64)
        self.labels = torch.empty(0, dtype=torch.int32)

    def __len__(self) -> int:
        return self.labels.numel()

    def retained_bytes(self) -> int:
        return tensor_bytes((self.packed, self.low, self.scale, self.hashes, self.labels))

    def reserve(self, x, labels, columns, hashes, excluded):
        base, extra = divmod(self.capacity, self.expected)
        counts = {}
        for label in self.labels.tolist():
            counts[label] = counts.get(label, 0) + 1
        selected = []
        current = set(excluded)
        values = hashes.tolist()
        for i, (label, value) in enumerate(zip(labels, values)):
            if len(self) + len(selected) >= self.capacity:
                break
            quota = base + int(columns[label] < extra)
            if value in current or counts.get(label, 0) >= quota:
                continue
            selected.append(i)
            current.add(value)
            counts[label] = counts.get(label, 0) + 1
        if selected:
            indices = torch.tensor(selected, dtype=torch.long)
            codes, low, scale = quantize(x.index_select(0, indices.to(x.device)))
            if self.size % 2:
                codes = F.pad(codes, (0, 1))
            packed = codes[:, 0::2] | (codes[:, 1::2] << 4)
            self.packed = torch.cat((self.packed, packed.cpu()))
            self.low = torch.cat((self.low, low.cpu()))
            self.scale = torch.cat((self.scale, scale.cpu()))
            self.hashes = torch.cat((self.hashes, hashes[indices]))
            new_labels = torch.tensor([labels[i] for i in selected], dtype=torch.int32)
            self.labels = torch.cat((self.labels, new_labels))
        return [i for i, value in enumerate(values) if value not in current]

    def trim(self, capacity: int) -> None:
        self.capacity = capacity
        if len(self) <= capacity:
            return
        # A larger than anticipated local head can reduce the available quota.
        groups = {}
        for i, label in enumerate(self.labels.tolist()):
            groups.setdefault(label, []).append(i)
        keep = []
        for depth in range(len(self)):
            for group in groups.values():
                if depth < len(group) and len(keep) < capacity:
                    keep.append(group[depth])
        indices = torch.tensor(sorted(keep), dtype=torch.long)
        self.packed = self.packed[indices]
        self.low = self.low[indices]
        self.scale = self.scale[indices]
        self.hashes = self.hashes[indices]
        self.labels = self.labels[indices]

    def unpack(self, device: torch.device) -> torch.Tensor:
        packed = self.packed.to(device)
        codes = torch.stack((packed & 15, packed >> 4), dim=2).flatten(1)
        flat = codes[:, :self.size].float() * self.scale.to(device)[:, None]
        return (flat + self.low.to(device)[:, None]).reshape(len(self), *self.shape)
'''
SOURCES['exp_0787']['routing'] = r'''from dataclasses import dataclass

import torch
from torch.nn import functional as F

from .specialist import tensor_bytes


def projections(body, device):
    matrices = []
    for width, seed in ((body.early_dim, 72137), (body.late_dim, 91081)):
        generator = torch.Generator().manual_seed(seed)
        matrix = torch.randn(width, 16, generator=generator)
        matrices.append(torch.linalg.qr(matrix, mode='reduced').Q.to(device))
    return matrices


def observe(model, x, count, matrices):
    logits, early, late = model(x.to(model.head.weight.dtype), count)
    logits = logits.float()
    local = F.log_softmax(logits, dim=1)
    if count > 1:
        top = logits.topk(2, dim=1).values
        margin = top[:, 0] - top[:, 1]
    else:
        margin = logits.new_zeros(logits.shape[0])
    confidence = torch.stack((local.amax(1), margin), dim=1)
    pair = torch.stack((
        F.normalize(early.float() @ matrices[0], dim=1),
        F.normalize(late.float() @ matrices[1], dim=1),
    ), dim=1)
    return local, confidence, pair


@dataclass
class Heads:
    # Axes are specialist, group (own/other), direction, coordinate.
    means: torch.Tensor
    weights: torch.Tensor | None

    def retained_bytes(self) -> int:
        size = tensor_bytes((self.means,))
        if self.weights is not None:
            size += tensor_bytes((self.weights,))
        return size


@dataclass
class Router:
    heads: Heads
    center: torch.Tensor
    scale: torch.Tensor
    coefficients: torch.Tensor

    def retained_bytes(self) -> int:
        return self.heads.retained_bytes() + tensor_bytes(
            (self.center, self.scale, self.coefficients)
        )

    def scores(self, confidence, pair):
        features = routing_features(confidence, pair, self.heads)
        return ((features - self.center) / self.scale) @ self.coefficients


def metadata(archives):
    sources, classes, folds = [], [], []
    next_class = 0
    for source, archive in enumerate(archives):
        mapping = {}
        counts = {}
        for label in archive.labels.tolist():
            if label not in mapping:
                mapping[label] = next_class
                next_class += 1
            group = mapping[label]
            rank = counts.get(group, 0)
            counts[group] = rank + 1
            sources.append(source)
            classes.append(group)
            folds.append((rank + group) % 4)
    return tuple(torch.tensor(v, dtype=torch.long) for v in (sources, classes, folds))


def group_weights(sources, classes, specialists, device):
    # Each class contributes one unit before normalizing within its source.
    mass = torch.bincount(classes)[classes].float().reciprocal()
    totals = torch.zeros(specialists).scatter_add_(0, sources, mass)
    mass = mass / totals[sources]
    own = sources[None, :] == torch.arange(specialists)[:, None]
    weights = torch.stack((own, ~own), dim=1).float() * mass
    weights = weights / weights.sum(-1, keepdim=True).clamp_min(1e-12)
    return weights.to(device)


def shuffled_pairs(pair, classes, seed):
    # Sort random keys inside each source-class block, independently per expert.
    generator = torch.Generator().manual_seed(seed)
    count, rows = pair.shape[:2]
    keys = torch.rand(count, rows, generator=generator, dtype=torch.float64)
    order = (keys + classes[None, :]).argsort(dim=1)
    restore = classes.argsort(stable=True).argsort()
    indices = order[:, restore].to(pair.device)
    late = pair[:, :, 1].gather(1, indices[:, :, None].expand(-1, -1, 16))
    return torch.stack((pair[:, :, 0], late), dim=2)


def fit_heads(pair, sources, classes, variant, seed):
    count = pair.shape[0]
    mass = group_weights(sources, classes, count, pair.device)
    means = (mass @ pair.flatten(2)).reshape(count, 2, 2, 16)
    # For exceptionally small archives a fold may remove a whole group.
    # Its fallback is the remaining group, with no fitted relationship.
    present = mass.sum(-1) > 0
    means = torch.where(present[:, :, None, None], means, means.flip(1))
    if variant == 'confidence_and_means':
        return Heads(means, None)
    if variant == 'shuffled_pairing':
        pair = shuffled_pairs(pair, classes, seed)
    centered = pair.transpose(1, 2)[:, None] - means.unsqueeze(3)
    left = (centered * mass[:, :, None, :, None]).transpose(-1, -2)
    covariance = left @ centered
    cross = left @ centered.flip(2)
    identity = torch.eye(16, device=pair.device, dtype=torch.float32)
    weights = torch.linalg.solve(covariance + 0.01 * identity, cross)
    return Heads(means, weights.contiguous())


def routing_features(confidence, pair, heads):
    centered = pair.transpose(1, 2)[:, None] - heads.means.unsqueeze(3)
    target = centered.flip(2)
    constant = target.square().sum(-1)
    differences = (constant[:, 1] - constant[:, 0]).transpose(1, 2)
    pieces = [confidence, differences]
    if heads.weights is not None:
        residual = target - centered @ heads.weights
        gains = constant - residual.square().sum(-1)
        pieces.append((gains[:, 0] - gains[:, 1]).transpose(1, 2))
    return torch.cat(pieces, dim=-1).transpose(0, 1)


def fit_coefficients(features, sources):
    # Keep the small optimizer independent of the acquisition graph and RNG.
    device = features.device
    with torch.inference_mode(False), torch.enable_grad():
        data = features.detach().cpu().clone()
        targets = sources.clone()
        mass = torch.bincount(targets)[targets].float().reciprocal()
        mass = mass / mass.sum()
        row_mass = mass[:, None, None] / data.shape[1]
        center = (data * row_mass).sum((0, 1))
        variance = ((data - center).square() * row_mass).sum((0, 1))
        scale = variance.sqrt().clamp_min(1e-6)
        data = (data - center) / scale
        coefficients = torch.zeros(data.shape[-1], requires_grad=True)
        optimizer = torch.optim.LBFGS(
            [coefficients], max_iter=20, line_search_fn='strong_wolfe'
        )

        def closure():
            optimizer.zero_grad(set_to_none=True)
            scores = data @ coefficients
            losses = F.cross_entropy(scores, targets, reduction='none')
            loss = (losses * mass).sum() + 0.01 * coefficients.square().sum()
            loss.backward()
            return loss

        optimizer.step(closure)
        return center.to(device), scale.to(device), coefficients.detach().to(device)


@torch.no_grad()
def calibrate(tasks, variant, device, batch_size):
    if len(tasks) < 2 or any(len(task.archive) == 0 for task in tasks):
        return None, 0
    archives = [task.archive for task in tasks]
    sources, classes, folds = metadata(archives)
    inputs = torch.cat([archive.unpack(device) for archive in archives])
    matrices = projections(tasks[0].model.body, device)
    count, rows = len(tasks), len(sources)
    confidence = torch.empty(count, rows, 2, device=device)
    pair = torch.empty(count, rows, 2, 16, device=device)
    for j, task in enumerate(tasks):
        model = task.model.evaluation_copy()
        for start in range(0, rows, batch_size):
            stop = min(start + batch_size, rows)
            _, conf, taps = observe(model, inputs[start:stop], task.labels.numel(), matrices)
            confidence[j, start:stop] = conf
            pair[j, start:stop] = taps
        del model
    width = 4 if variant == 'confidence_and_means' else 6
    training = torch.zeros(rows, count, width, device=device)
    workspace = tensor_bytes((inputs, confidence, pair, training, sources, classes, folds))
    del inputs
    for fold in range(4):
        train = torch.where(folds != fold)[0]
        test = torch.where(folds == fold)[0]
        if not test.numel():
            continue
        test_dev = test.to(device)
        if not train.numel():
            training[test_dev, :, :2] = confidence[:, test_dev].transpose(0, 1)
            continue
        heads = fit_heads(
            pair.index_select(1, train.to(device)), sources[train], classes[train],
            variant, 35191 + fold,
        )
        training[test_dev] = routing_features(
            confidence.index_select(1, test_dev), pair.index_select(1, test_dev), heads
        )
        del heads
    center, scale, coefficients = fit_coefficients(training, sources)
    heads = fit_heads(pair, sources, classes, variant, 35195)
    return Router(heads, center, scale, coefficients), workspace
'''
SOURCES['exp_0787']['candidate'] = r'''import math
from copy import deepcopy
from dataclasses import dataclass

import torch
from torch import nn
from torch.nn import functional as F

from .interface import BaseLearner, TaskSpec

from .routing import calibrate, observe, projections
from .specialist import (
    ALLOWANCE,
    BUDGET,
    HEAD_BYTES,
    Archive,
    Specialist,
    fingerprint_key,
    fingerprints,
    make_body,
    module_bytes,
    router_input,
    tensor_bytes,
)


@dataclass
class Task:
    task_id: int
    model: Specialist
    labels: torch.Tensor
    archive: Archive

    def retained_bytes(self) -> int:
        return module_bytes(self.model) + tensor_bytes((self.labels,)) + self.archive.retained_bytes()


class CandidateLearner(BaseLearner):
    """Independent specialists with cross-fitted conditional prediction routing."""

    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        self.device = torch.device(spec.device)
        self.variant = str(hparams.get('router_variant', 'full')).lower()
        self.variant = self.variant.replace('-', '_').replace(' ', '_')
        if self.variant not in ('full', 'confidence_and_means', 'shuffled_pairing'):
            raise ValueError('Unknown router_variant')
        self.batch_size = max(1, int(hparams.get('calibration_batch_size', 128)))
        self.expected = max(1, math.ceil(spec.num_classes / spec.num_tasks))
        self.input_size = math.prod(spec.input_shape)
        self.tasks: list[Task] = []
        self.active: Task | None = None
        self.optimizer = None
        self.router = None
        self.key = None
        self.steps = 0
        self.last_calibration_tensor_bytes = 0

    def _capacity(self, model, count):
        # Reserve the same head allowance for all controls, even when gains are off.
        fixed = model.frozen_size(count) + count * 8 + HEAD_BYTES + ALLOWANCE
        per_row = (self.input_size + 1) // 2 + 20
        return max(0, min(80, (BUDGET - fixed) // per_row))

    def on_task_start(self, task_id: int) -> None:
        if self.active is not None:
            raise RuntimeError('Complete the active task before starting another')
        if self.tasks:
            body = deepcopy(self.tasks[-1].model.body).float()
            body.requires_grad_(True)
            for layer in body.modules():
                if isinstance(layer, nn.BatchNorm2d):
                    layer.reset_running_stats()
        else:
            body = make_body(self.spec, int(self.hparams.get('hidden_dim', 128)))
        model = Specialist(body, self.spec.num_classes).to(self.device)
        model.train(True)
        capacity = self._capacity(model, self.expected)
        archive = Archive(self.spec.input_shape, capacity, self.expected)
        self.active = Task(
            task_id, model, torch.empty(0, dtype=torch.long, device=self.device), archive
        )
        self.optimizer = torch.optim.SGD(
            model.parameters(), lr=0.05, momentum=0.9, weight_decay=0.0005
        )
        self.steps = 0
        self.key = fingerprint_key(self.input_size, self.device)

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        task = self.active
        if task is None or task.task_id != task_id:
            raise RuntimeError('train_step requires the active task')
        x = x.detach().to(device=self.device, dtype=torch.float32)
        labels = y.detach().long().cpu().tolist()
        columns = {label: i for i, label in enumerate(task.labels.tolist())}
        for label in labels:
            if label not in columns:
                columns[label] = len(columns)
        if len(columns) != task.labels.numel():
            task.labels = torch.tensor(list(columns), dtype=torch.long, device=self.device)
        excluded = set(task.archive.hashes.tolist())
        for old in self.tasks:
            excluded.update(old.archive.hashes.tolist())
        hashes = fingerprints(x, self.key)
        keep = task.archive.reserve(x, labels, columns, hashes, excluded)
        if not keep:
            return 0.0
        indices = torch.tensor(keep, dtype=torch.long, device=self.device)
        targets = torch.tensor(
            [columns[labels[i]] for i in keep], dtype=torch.long, device=self.device
        )
        task.model.train(True)
        # A singleton with a one-pixel final map cannot estimate batch variance.
        if len(keep) == 1 and len(self.spec.input_shape) == 3:
            height, width = self.spec.input_shape[-2:]
            if height <= 8 and width <= 8:
                for layer in task.model.modules():
                    if isinstance(layer, nn.BatchNorm2d):
                        layer.train(False)
        self.steps += 1
        rate = 0.05 * min(self.steps / 10.0, 1.0)
        for group in self.optimizer.param_groups:
            group['lr'] = rate
        self.optimizer.zero_grad(set_to_none=True)
        logits, _, _ = task.model(x.index_select(0, indices), len(columns))
        loss = F.cross_entropy(logits, targets)
        loss.backward()
        self.optimizer.step()
        return float(loss.detach().item())

    @torch.no_grad()
    def predict_with_diagnostics(self, x: torch.Tensor):
        """Return global scores, task log probabilities, and local label/log-probability pairs.

        Task columns follow acquisition order. No evaluation labels are consumed.
        """
        tasks = list(self.tasks)
        router = self.router
        if self.active is not None and self.active.labels.numel():
            self.active.model.train(False)
            tasks.append(self.active)
            router, _ = calibrate(tasks, self.variant, self.device, self.batch_size)
        x = x.to(device=self.device, dtype=torch.float32)
        if not tasks:
            return (
                x.new_zeros((len(x), self.spec.num_classes)),
                x.new_empty((len(x), 0)),
                [],
            )
        inputs = router_input(x)
        matrices = projections(tasks[0].model.body, self.device)
        locals_by_task = []
        confidence, pairs = [], []
        for task in tasks:
            model = task.model.evaluation_copy()
            local, conf, pair = observe(model, inputs, task.labels.numel(), matrices)
            locals_by_task.append((task.labels.clone(), local))
            confidence.append(conf)
            pairs.append(pair)
            del model
        if len(tasks) == 1:
            task_logp = x.new_zeros((len(x), 1))
        else:
            confidence = torch.stack(confidence)
            if router is None:
                # No archive can fit for unusually large inputs.
                scores = confidence[:, :, 0].transpose(0, 1)
            else:
                scores = router.scores(confidence, torch.stack(pairs))
            task_logp = F.log_softmax(scores, dim=1)
        output = x.new_full((len(x), self.spec.num_classes), -torch.inf)
        for j, (labels, local) in enumerate(locals_by_task):
            joint = task_logp[:, j:j + 1] + local
            previous = output.index_select(1, labels)
            output.index_copy_(1, labels, torch.logaddexp(previous, joint))
        output.masked_fill_(torch.isneginf(output), -1e9)
        return output, task_logp, locals_by_task

    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:
        return self.predict_with_diagnostics(x)[0]

    def on_task_end(self, task_id: int) -> None:
        task = self.active
        if task is None or task.task_id != task_id:
            raise RuntimeError('on_task_end requires the active task')
        self.optimizer = None
        self.key = None
        self.active = None
        self.steps = 0
        count = task.labels.numel()
        if not count:
            return
        task.archive.trim(self._capacity(task.model, count))
        task.model.compact(count)
        self.tasks.append(task)
        self.router = None
        self.router, self.last_calibration_tensor_bytes = calibrate(
            self.tasks, self.variant, self.device, self.batch_size
        )
        if self.memory_usage()['retained_bytes'] > BUDGET * len(self.tasks):
            raise RuntimeError('Persistent specialist storage exceeds the task budget')

    def memory_usage(self) -> dict:
        """Count retained tensor storage and separate transient acquisition allocations.

        Calibration bytes cover the extracted dataset and fitting rows, not peak
        allocator usage or temporary convolution and linear algebra workspaces.
        """
        per_task = [task.retained_bytes() for task in self.tasks]
        router_bytes = 0 if self.router is None else self.router.retained_bytes()
        active_model = active_archive = optimizer_bytes = gradients = 0
        if self.active is not None:
            model = self.active.model
            active_model = module_bytes(model)
            gradients = tensor_bytes(p.grad for p in model.parameters() if p.grad is not None)
            active_archive = self.active.archive.retained_bytes() + tensor_bytes(
                (self.active.labels,)
            )
        if self.optimizer is not None:
            optimizer_bytes = tensor_bytes(
                value for state in self.optimizer.state.values()
                for value in state.values() if torch.is_tensor(value)
            )
        return {
            'retained_bytes': sum(per_task) + router_bytes,
            'specialist_archive_and_map_bytes': per_task,
            'router_bytes': router_bytes,
            'budget_bytes': BUDGET * len(self.tasks),
            'active_model_bytes': active_model,
            'active_gradient_bytes': gradients,
            'active_optimizer_bytes': optimizer_bytes,
            'active_archive_and_map_bytes': active_archive,
            'active_fingerprint_key_bytes': 0 if self.key is None else tensor_bytes((self.key,)),
            'last_calibration_dataset_bytes': self.last_calibration_tensor_bytes,
        }
'''


# exp_0849 · joint discriminant
SOURCES['exp_0849'] = {}
SOURCES['exp_0849']['interface'] = r'''from abc import ABC, abstractmethod
from dataclasses import dataclass

import torch


@dataclass(frozen=True)
class TaskSpec:
    input_shape: tuple[int, ...]
    num_classes: int
    num_tasks: int
    device: str


class BaseLearner(ABC):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        self.spec = spec
        self.hparams = dict(hparams)

    @abstractmethod
    def on_task_start(self, task_id: int) -> None: ...

    @abstractmethod
    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float: ...

    @abstractmethod
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor: ...

    @abstractmethod
    def on_task_end(self, task_id: int) -> None: ...
'''
SOURCES['exp_0849']['joint_discriminant'] = r'''"""Streaming discriminant for fixed vector representations."""

import torch


class JointDiscriminant:
    def __init__(self, dimension: int, classes: int, device: torch.device, seed: int, arm: str = 'conditional') -> None:
        self.d = dimension
        self.r = min(12, dimension)
        self.device = device
        self.arm = arm
        generator = torch.Generator(device='cpu').manual_seed(seed + 4109)
        self.R = torch.linalg.qr(torch.randn(dimension, self.r, generator=generator), mode='reduced').Q.to(device)
        self.n = torch.zeros(classes, device=device)
        self.s = torch.zeros(classes, dimension, device=device)
        self.G = torch.zeros(dimension, dimension, device=device)
        self.J = {}
        self.cache = None
        self.current = False
        self.diagnostics = {'fits': 0, 'retries': 0, 'fit_fallbacks': 0, 'class_fallbacks': [], 'eigenvalue_repairs': 0, 'H_norms': [], 'nonfinite_scores': torch.zeros((), device=device, dtype=torch.long)}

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
        self.diagnostics['eigenvalue_repairs'] += int(repair.sum().item())
        repaired = (vectors * values.clamp_min(1e-5).unsqueeze(-2)) @ vectors.transpose(-1, -2)
        matrix = torch.where(repair[..., None, None], repaired, matrix)
        factor, info = torch.linalg.cholesky_ex(matrix)
        valid = valid & (info == 0) & torch.isfinite(factor).all(dim=(-2, -1))
        return torch.where(valid[..., None, None], factor, eye), valid

    @torch.no_grad()
    def fit(self, seen: torch.Tensor) -> bool:
        self.current = False
        self.cache = None
        self.diagnostics['fits'] += 1
        self.diagnostics['H_norms'] = []
        try:
            with torch.autocast(device_type=self.device.type, enabled=False):
                if not torch.equal(self.n > 0, seen) or not bool(seen.any().item()):
                    raise ValueError('Inconsistent represented classes')
                self.cache = self._fit(seen.nonzero().flatten())
                self.current = True
        except (RuntimeError, ValueError):
            self.diagnostics['fit_fallbacks'] += 1
        return self.current

    def _fit(self, labels: torch.Tensor) -> dict:
        counts = self.n[labels].double()
        sums = self.s[labels].double()
        means = sums / counts[:, None]
        covariance = (self.G.double() - sums.T @ means) / counts.sum()
        covariance = (covariance + covariance.T) * 0.5
        if not bool(torch.isfinite(covariance).all().item()):
            raise ValueError('Invalid pooled covariance')
        penalty = (0.1 * covariance.diagonal().mean()).clamp_min(1e-6)
        pooled = covariance.clone()
        for attempt in range(5):
            pooled.diagonal().copy_(covariance.diagonal() + penalty)
            factor, info = torch.linalg.cholesky_ex(pooled)
            if int(info.item()) == 0:
                break
            if attempt == 4:
                raise ValueError('Invalid shared factor')
            self.diagnostics['retries'] += 1
            penalty *= 10.0
        center = means.mean(0)
        delta = means - center
        linear = torch.cholesky_solve(delta.T, factor)
        bias = -(center @ linear) - 0.5 * (delta * linear.T).sum(1)
        cache = {'labels': labels, 'linear': linear.float(), 'bias': bias.float()}
        if not bool(torch.isfinite(cache['linear']).all().item() and torch.isfinite(cache['bias']).all().item()):
            raise ValueError('Invalid shared scores')
        if self.arm == 'shared':
            return cache
        probe = self.R.double()
        pr = pooled @ probe
        small, valid = self._small_factor(probe.T @ pr)
        if not bool(valid.item()):
            raise ValueError('Invalid pooled probe factor')
        u = torch.linalg.solve_triangular(small, probe.T, upper=False).T
        pu = pooled @ u
        sr = covariance @ probe
        eye = torch.eye(self.r, dtype=torch.float64, device=self.device)
        cache['u'] = u.float()
        cache['centers'] = (means @ u).float()
        if not bool(torch.isfinite(cache['u']).all().item() and torch.isfinite(cache['centers']).all().item()):
            raise ValueError('Invalid probe coordinates')
        parts = {'precision': [], 'logdet': []}
        if self.arm == 'conditional':
            parts.update({'A': [], 'offset': [], 'B': []})
        ordered = labels.tolist()
        for start in range(0, len(ordered), 16):
            subset = ordered[start:start + 16]
            mu = means[start:start + 16]
            n = counts[start:start + 16]
            sketch = torch.stack([self.J[c] for c in subset]).double()
            class_sr = sketch / n[:, None, None] - mu[:, :, None] * (mu @ probe)[:, None, :]
            cr = pr + 0.25 * (class_sr - sr)
            cu = torch.linalg.solve_triangular(small, cr.transpose(1, 2), upper=False).transpose(1, 2)
            m = u.T @ cu
            m = (m + m.transpose(1, 2)) * 0.5
            chol, valid = self._small_factor(m)
            precision = torch.cholesky_solve(eye.expand(len(subset), -1, -1), chol) - eye
            logdet = 2.0 * chol.diagonal(dim1=1, dim2=2).log().sum(1)
            values = {'precision': precision, 'logdet': logdet}
            if self.arm == 'conditional':
                residual = cu - pu @ m
                h = torch.cholesky_solve(residual.transpose(1, 2), chol).transpose(1, 2)
                h = torch.where(valid[:, None, None], h, 0.0)
                rhs = h.transpose(0, 1).reshape(self.d, -1)
                a = torch.cholesky_solve(rhs, factor).reshape(self.d, len(subset), self.r).transpose(0, 1)
                b = h.transpose(1, 2) @ a
                values.update({'A': a, 'offset': (mu[:, :, None] * a).sum(1), 'B': (b + b.transpose(1, 2)) * 0.5})
            for value in values.values():
                valid = valid & torch.isfinite(value.float().reshape(len(subset), -1)).all(1)
            failed = (~valid) & (n >= 2)
            self.diagnostics['class_fallbacks'].extend([subset[i] for i in failed.nonzero().flatten().tolist()])
            active = valid & (n >= 2)
            if self.arm == 'conditional':
                self.diagnostics['H_norms'].extend(torch.where(active, h.flatten(1).norm(dim=1), 0.0).tolist())
            for key, value in values.items():
                mask = active.reshape(-1, *([1] * (value.ndim - 1)))
                parts[key].append(torch.where(mask, value, 0.0).float())
        for key, tensors in parts.items():
            cache[key] = torch.cat(tensors, dim=0)
        if 'A' in cache:
            cache['A'] = cache['A'].transpose(0, 1).reshape(self.d, -1).contiguous()
        return cache

    @torch.no_grad()
    def components(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        with torch.autocast(device_type=self.device.type, enabled=False):
            x = x.float()
            cache = self.cache
            shared = x @ cache['linear'] + cache['bias']
            if self.arm == 'shared':
                return shared, torch.zeros_like(shared)
            t = (x @ cache['u'])[:, None, :] - cache['centers']
            correction = -0.5 * (cache['logdet'] + torch.einsum('nkr,krs,nks->nk', t, cache['precision'], t))
            if self.arm == 'conditional':
                xa = (x @ cache['A']).reshape(x.shape[0], cache['labels'].numel(), self.r)
                correction += ((xa - cache['offset']) * t).sum(2)
                correction -= 0.5 * torch.einsum('nkr,krs,nks->nk', t, cache['B'], t)
            return shared, correction
'''
SOURCES['exp_0849']['candidate'] = r'''import math

import torch
import torch.nn.functional as F
from torch import nn

from .interface import BaseLearner, TaskSpec

from .joint_discriminant import JointDiscriminant


class SpatialBranch(nn.Module):
    def __init__(self, num_classes: int) -> None:
        super().__init__()
        self.mixer = nn.Sequential(
            nn.Conv2d(43, 16, 1), nn.GroupNorm(4, 16), nn.ReLU(),
            nn.Conv2d(16, 16, 3, padding=1, groups=16),
            nn.Conv2d(16, 16, 1), nn.GroupNorm(4, 16), nn.ReLU(),
            nn.AdaptiveAvgPool2d((2, 2)), nn.Flatten(),
        )
        self.output = nn.Linear(64, num_classes)
        nn.init.zeros_(self.output.weight)
        nn.init.zeros_(self.output.bias)
        self.detail = nn.Conv2d(129, 4, 1, bias=False)
        nn.init.zeros_(self.detail.weight)
        self.detail_gate = nn.Conv2d(43, 4, 1, bias=True)
        nn.init.zeros_(self.detail_gate.weight)
        nn.init.zeros_(self.detail_gate.bias)

    def forward(self, coarse: torch.Tensor, detail: torch.Tensor) -> torch.Tensor:
        projected = self.mixer[0](coarse)
        residual = self.detail(detail)
        gain = 1.0 + torch.tanh(self.detail_gate(coarse))
        projected = torch.cat((projected[:, :4] + gain * residual, projected[:, 4:]), dim=1)
        for layer in list(self.mixer)[1:]:
            projected = layer(projected)
        return projected


class _SpatialLearner(BaseLearner):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        self.device = torch.device(spec.device)
        self.num_classes = int(spec.num_classes)
        self.seed = int(hparams.get("seed", 0))
        self.refresh_every = max(1, int(hparams.get("refresh_every", 32)))
        self.ridge_frac = float(hparams.get("ridge_frac", 0.1))
        self.spatial = len(spec.input_shape) == 3
        self.rgb = self.spatial and int(spec.input_shape[0]) == 3
        self.joint_readout = hparams.get('joint_readout', 'conditional')
        if self.joint_readout not in ('parent', 'shared', 'marginal', 'conditional'):
            raise ValueError('Unknown joint_readout')
        self.joint = None
        self.control = bool(hparams.get("coactivation_control", False))
        self.pooled_control = bool(hparams.get("pooled_covariance_control", False))
        self.detail_zeroed = bool(hparams.get("detail_zeroed", hparams.get("detail_zeroed_control", False)))
        self.unsigned_detail_control = bool(hparams.get("unsigned_detail_control", False))
        self.generator = torch.Generator(device="cpu").manual_seed(self.seed)
        self.replay_generator = torch.Generator(device="cpu").manual_seed(self.seed + 3)
        self.freqs = []
        self.texture_ready = True
        self.bootstrap_diagnostics = {"status": "not_applicable", "patches": 0, "valid_patches": 0, "mean_eigenvalue": 0.0, "cluster_counts": [], "class_counts": {}}
        self.readout_diagnostics = {"effective_ranks": [], "factorization_retries": 0, "factorizations": 0}
        if self.spatial:
            self.channels = int(spec.input_shape[0])
            color_dim = self.channels * 64
            edge_dim = 128
            texture_dim = 512
            for dim in (color_dim, edge_dim, texture_dim, color_dim + edge_dim + texture_dim):
                frequency = torch.randn(dim, 48, generator=self.generator) * math.sqrt(2.0)
                if not self.rgb:
                    self.freqs.append(frequency.to(self.device))
            sobel = torch.tensor([[-1.0, 0.0, 1.0], [-2.0, 0.0, 2.0], [-1.0, 0.0, 1.0]]).reshape(1, 1, 3, 3)
            self.sobel_x = sobel.to(self.device)
            self.sobel_y = sobel.transpose(2, 3).contiguous().to(self.device)
            filters = torch.randn(32, self.channels, 5, 5, generator=self.generator)
            filters = filters - filters.mean(dim=(1, 2, 3), keepdim=True)
            filters = filters / filters.flatten(1).norm(dim=1).clamp_min(1e-8).view(-1, 1, 1, 1)
            self.filters = filters.to(self.device)
            self.filter_bias = torch.zeros(32, device=self.device)
            if self.rgb:
                self.texture_ready = bool(hparams.get("random_texture_control", False))
                self.bootstrap_diagnostics["status"] = "random_control" if self.texture_ready else "pending"
                frequency_generator = torch.Generator(device="cpu").manual_seed(self.seed + 1)
                fourth_dim = color_dim + edge_dim + texture_dim if self.control else 512
                for dim in (color_dim, edge_dim, texture_dim, fourth_dim):
                    self.freqs.append((torch.randn(dim, 96, generator=frequency_generator) * math.sqrt(2.0)).to(self.device))
                pair_generator = torch.Generator(device="cpu").manual_seed(self.seed + 2)
                pairs = torch.triu_indices(32, 32, offset=1)
                selected = torch.randperm(pairs.shape[1], generator=pair_generator)[:32]
                self.pair_a = pairs[0, selected].to(self.device)
                self.pair_b = pairs[1, selected].to(self.device)
                self.branches = nn.ModuleList()
                self.owned_classes: list[list[int]] = []
                self.class_owner = [-1 for _ in range(self.num_classes)]
                self.active_branch = -1
                self.optimizer = None
                self.reservoir = [[] for _ in range(self.num_classes)]
                self.reservoir_seen = [0 for _ in range(self.num_classes)]
                self.router_coefficients = torch.zeros(0, 65, device=self.device)
        else:
            frequency = torch.randn(math.prod(spec.input_shape), 192, generator=self.generator)
            self.freqs.append((frequency * math.sqrt(2.0)).to(self.device))
        self.blocks = 4 if self.rgb else 1
        self.feat_dim = 192 if self.rgb else 384
        self.counts = torch.zeros(self.num_classes, device=self.device)
        self.sums = torch.zeros(self.num_classes, self.blocks, self.feat_dim, device=self.device)
        self.grams: dict[int, torch.Tensor] = {}
        self.weight = torch.zeros(self.blocks, self.feat_dim, self.num_classes, device=self.device)
        self.bias = torch.zeros(self.blocks, self.num_classes, device=self.device)
        self.seen_mask = torch.zeros(self.num_classes, dtype=torch.bool, device=self.device)
        self.gaussian_blocks = []
        self.updates = 0
        self.dirty = False

    def _bootstrap(self, x: torch.Tensor) -> None:
        self.texture_ready = True
        if x.shape[0] == 0 or x.shape[2] < 5 or x.shape[3] < 5:
            self.bootstrap_diagnostics["status"] = "image_too_small"
            return
        patches = F.unfold(x, kernel_size=5, stride=2).transpose(1, 2).reshape(-1, self.channels * 25)
        if patches.shape[0] > 2048:
            indices = torch.randperm(patches.shape[0], generator=self.generator)[:2048]
            patches = patches[indices.to(patches.device)]
        self.bootstrap_diagnostics["patches"] = int(patches.shape[0])
        patches = patches.to(device="cpu", dtype=torch.float64)
        mean = patches.mean(dim=0)
        centered = patches - mean
        covariance = centered.T @ centered / float(patches.shape[0])
        eigenvalues, eigenvectors = torch.linalg.eigh(covariance)
        mean_eigenvalue = float(eigenvalues.mean().item())
        self.bootstrap_diagnostics["mean_eigenvalue"] = mean_eigenvalue
        if mean_eigenvalue <= 1e-12:
            self.bootstrap_diagnostics["status"] = "degenerate_covariance"
            return
        eigenvalues = eigenvalues.clamp_min(0.1 * mean_eigenvalue)
        whitening = (eigenvectors * eigenvalues.rsqrt().reshape(1, -1)) @ eigenvectors.T
        whitened = centered @ whitening
        norms = whitened.norm(dim=1)
        valid = torch.nonzero(norms > 1e-12, as_tuple=False).reshape(-1)
        self.bootstrap_diagnostics["valid_patches"] = int(valid.numel())
        if valid.numel() < 32:
            self.bootstrap_diagnostics["status"] = "insufficient_valid_patches"
            return
        whitened = whitened[valid] / norms[valid].reshape(-1, 1)
        initial = torch.randperm(whitened.shape[0], generator=self.generator)[:32]
        centroids = whitened[initial].clone()
        for _ in range(6):
            assignments = (whitened @ centroids.T).argmax(dim=1)
            sums = torch.zeros_like(centroids)
            sums.index_add_(0, assignments, whitened)
            counts = torch.bincount(assignments, minlength=32)
            random_dirs = torch.randn(centroids.shape, generator=self.generator, dtype=centroids.dtype)
            centroids = torch.where((counts >= 4).reshape(-1, 1), F.normalize(sums, dim=1), F.normalize(random_dirs, dim=1))
        self.bootstrap_diagnostics["cluster_counts"] = counts.tolist()
        self.bootstrap_diagnostics["status"] = "fitted"
        kernels = centroids @ whitening.T
        self.filters = kernels.reshape(32, self.channels, 5, 5).to(device=self.device, dtype=torch.float32)
        self.filter_bias = (-(kernels @ mean)).to(device=self.device, dtype=torch.float32)

    def _features(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor | None]:
        features, grid, _ = self._all_features(x)
        return features, grid

    def _all_features(self, x: torch.Tensor):
        n = x.shape[0]
        if not self.spatial:
            flat = F.normalize(x.reshape(n, -1), dim=1, eps=1e-8)
            projected = flat @ self.freqs[0]
            return (torch.cat((projected.cos(), projected.sin()), dim=1) / math.sqrt(192.0)).unsqueeze(1), None, None
        color_grid = F.adaptive_avg_pool2d(x, (8, 8))
        color = F.normalize(color_grid.reshape(n, -1), dim=1, eps=1e-8)
        gray = x.mean(dim=1, keepdim=True)
        gx = F.conv2d(gray, self.sobel_x, padding=1)
        gy = F.conv2d(gray, self.sobel_y, padding=1)
        magnitude = torch.sqrt(gx.square() + gy.square() + 1e-12)
        position = torch.remainder(torch.atan2(gy, gx), math.pi) * (8.0 / math.pi)
        lower = torch.floor(position)
        fraction = position - lower
        indices = lower.long().remainder(8)
        bins = []
        for k in range(8):
            low = (indices == k).to(x.dtype) * (1.0 - fraction)
            high = (indices == ((k - 1) % 8)).to(x.dtype) * fraction
            bins.append(magnitude * (low + high))
        orientations = torch.cat(bins, dim=1)
        edge = F.normalize(F.adaptive_avg_pool2d(orientations, (4, 4)).reshape(n, -1), dim=1, eps=1e-8)
        response = F.conv2d(x, self.filters, self.filter_bias, padding=2)
        response = F.relu(response) if self.channels == 3 else response.abs()
        pooled = F.adaptive_avg_pool2d(response, (4, 4))
        texture = F.normalize(pooled.reshape(n, -1), dim=1, eps=1e-8)
        joint = torch.cat((color, edge, texture), dim=1) / math.sqrt(3.0)
        if self.rgb and not self.control:
            products = response[:, self.pair_a] * response[:, self.pair_b]
            covariance = F.adaptive_avg_pool2d(products, (4, 4)) - pooled[:, self.pair_a] * pooled[:, self.pair_b]
            covariance = covariance.reshape(n, -1)
            fourth = F.normalize(covariance.sign() * covariance.abs().sqrt(), dim=1, eps=1e-8)
        else:
            fourth = joint
        vector = None
        if self.rgb and self.joint_readout != 'parent':
            vector = torch.cat((color, edge, texture, fourth), dim=1).float() / 2.0
        blocks = []
        for view, frequency in zip((color, edge, texture, fourth), self.freqs):
            projected = view @ frequency
            blocks.append(torch.cat((projected.cos(), projected.sin()), dim=1))
        if self.rgb:
            grid = torch.cat((color_grid, F.adaptive_avg_pool2d(orientations, (8, 8)), F.adaptive_avg_pool2d(response, (8, 8))), dim=1)
            return torch.stack(blocks, dim=1) / math.sqrt(96.0), grid, vector
        return (torch.cat(blocks, dim=1) / (2.0 * math.sqrt(48.0))).unsqueeze(1), None, None

    def _refresh_rgb(self, indices: torch.Tensor) -> None:
        labels = indices.tolist()
        k = len(labels)
        counts = self.counts[indices].to(dtype=torch.float64)
        all_means = self.sums[indices].to(dtype=torch.float64) / counts[:, None, None]
        cached = []
        ranks = []
        for block in range(self.blocks):
            means = all_means[:, block]
            grand = means.mean(dim=0)
            pooled = torch.zeros(self.feat_dim, self.feat_dim, dtype=torch.float64, device=self.device)
            for start in range(0, k, 16):
                end = min(start + 16, k)
                moments = torch.stack([self.grams[label][block] for label in labels[start:end]]).to(dtype=torch.float64)
                moments = moments / counts[start:end, None, None]
                chunk_means = means[start:end]
                pooled += (moments - chunk_means.unsqueeze(2) * chunk_means.unsqueeze(1)).sum(dim=0) / k
            pooled = (pooled + pooled.T) * 0.5
            jitter = (0.1 * pooled.diagonal().sum() / self.feat_dim).clamp_min(1e-6)
            eye = torch.eye(self.feat_dim, dtype=torch.float64, device=self.device)
            retries = 0
            while True:
                factor, info = torch.linalg.cholesky_ex(pooled + jitter * eye)
                if int(info.item()) == 0:
                    break
                jitter = jitter * 10.0
                retries += 1
            self.readout_diagnostics["factorizations"] += 1
            self.readout_diagnostics["factorization_retries"] += retries
            whitened_means = torch.linalg.solve_triangular(factor, (means - grand).T, upper=False)
            if k > 1:
                u, singular, _ = torch.linalg.svd(whitened_means, full_matrices=False)
                tolerance = singular[0] * max(whitened_means.shape) * torch.finfo(singular.dtype).eps
                rank = min(8, k - 1, int((singular > tolerance).sum().item()))
                u = u[:, :rank]
            else:
                rank = 0
                u = whitened_means[:, :0]
            ranks.append(rank)
            linear = torch.linalg.solve_triangular(factor.T, whitened_means, upper=True)
            intercept = -(grand @ linear) - 0.5 * whitened_means.square().sum(dim=0)
            if rank:
                projection = torch.linalg.solve_triangular(factor.T, u, upper=True)
                projected_means = (means - grand) @ projection
                small_eye = torch.eye(rank, dtype=torch.float64, device=self.device)
                corrections, logdets = [], []
                for start in range(0, k, 16):
                    end = min(start + 16, k)
                    if self.pooled_control:
                        covariance = small_eye.expand(end - start, -1, -1)
                    else:
                        moments = torch.stack([self.grams[label][block] for label in labels[start:end]]).to(dtype=torch.float64)
                        moments = moments / counts[start:end, None, None]
                        projected = projection.T.unsqueeze(0) @ moments @ projection.unsqueeze(0)
                        center = means[start:end] @ projection
                        covariance = 0.5 * small_eye + 0.5 * (projected - center.unsqueeze(2) * center.unsqueeze(1))
                        covariance = (covariance + covariance.transpose(1, 2)) * 0.5
                        covariance = torch.where(counts[start:end, None, None] < 2, small_eye, covariance)
                    values, vectors = torch.linalg.eigh(covariance)
                    values = values.clamp_min(1e-6)
                    inverse = (vectors * values.reciprocal().unsqueeze(1)) @ vectors.transpose(1, 2)
                    corrections.append(inverse - small_eye)
                    logdets.append(values.log().sum(dim=1))
                correction = torch.cat(corrections)
                logdet = torch.cat(logdets)
            else:
                projection = torch.zeros(self.feat_dim, 0, dtype=torch.float64, device=self.device)
                projected_means = torch.zeros(k, 0, dtype=torch.float64, device=self.device)
                correction = torch.zeros(k, 0, 0, dtype=torch.float64, device=self.device)
                logdet = torch.zeros(k, dtype=torch.float64, device=self.device)
            cached.append(tuple(t.to(dtype=torch.float32) for t in (linear, intercept, grand, projection, projected_means, correction, logdet)))
        self.gaussian_blocks = cached
        self.readout_diagnostics["effective_ranks"] = ranks

    def _refresh(self) -> None:
        seen = self.counts > 0
        indices = torch.nonzero(seen, as_tuple=False).reshape(-1)
        k = int(indices.numel())
        if k == 0:
            self.seen_mask = seen
            self.dirty = False
            return
        if self.rgb:
            self._refresh_rgb(indices)
            self.seen_mask = seen
            self.dirty = False
            return
        mean = torch.zeros(self.blocks, self.feat_dim, device=self.device)
        gram = torch.zeros(self.blocks, self.feat_dim, self.feat_dim, device=self.device)
        class_means = []
        for index in indices.tolist():
            class_mean = self.sums[index] / self.counts[index]
            class_means.append(class_mean)
            mean.add_(class_mean, alpha=1.0 / k)
            gram.add_(self.grams[index] / self.counts[index], alpha=1.0 / k)
        gram = gram - mean.unsqueeze(2) * mean.unsqueeze(1)
        gram = (gram + gram.transpose(1, 2)) * 0.5
        cross = torch.stack([(value - mean) / k for value in class_means], dim=2)
        matrix = gram.to(device="cpu", dtype=torch.float64)
        rhs = cross.to(device="cpu", dtype=torch.float64)
        penalty = (self.ridge_frac * matrix.diagonal(dim1=1, dim2=2).sum(dim=1) / self.feat_dim).clamp_min(1e-6)
        eye = torch.eye(self.feat_dim, dtype=torch.float64).unsqueeze(0)
        while True:
            factor, info = torch.linalg.cholesky_ex(matrix + penalty[:, None, None] * eye)
            if bool((info == 0).all().item()):
                break
            penalty = torch.where(info != 0, penalty * 10.0, penalty)
        fitted = torch.cholesky_solve(rhs, factor)
        intercept = 1.0 / k - torch.bmm(mean.to(device="cpu", dtype=torch.float64).unsqueeze(1), fitted).squeeze(1)
        self.weight.zero_()
        self.bias.zero_()
        self.weight[:, :, indices] = fitted.to(device=self.device, dtype=torch.float32)
        self.bias[:, indices] = intercept.to(device=self.device, dtype=torch.float32)
        self.seen_mask = seen
        self.dirty = False

    def _scores(self, features: torch.Tensor) -> torch.Tensor:
        if not self.rgb:
            return (torch.einsum("nbd,bdc->nbc", features, self.weight) + self.bias).mean(dim=1)
        indices = torch.nonzero(self.seen_mask, as_tuple=False).reshape(-1)
        scores = torch.zeros(features.shape[0], self.num_classes, device=self.device)
        total = torch.zeros(features.shape[0], indices.numel(), device=self.device)
        for block, values in enumerate(self.gaussian_blocks):
            linear, intercept, grand, projection, centers, correction, logdet = values
            z = features[:, block]
            block_scores = z @ linear + intercept
            if projection.shape[1] > 0:
                residual = ((z - grand) @ projection)[:, None, :] - centers[None, :, :]
                quadratic = torch.einsum("nkr,krs,nks->nk", residual, correction, residual)
                block_scores = block_scores - 0.5 * (quadratic + logdet)
            total += block_scores
        scores[:, indices] = total / self.blocks
        return scores

    def _offsets(self, features: torch.Tensor) -> torch.Tensor:
        scores = self._scores(features)
        if bool(self.seen_mask.any().item()):
            selected = scores[:, self.seen_mask]
            selected = selected - selected.mean(dim=1, keepdim=True)
            selected = selected / selected.square().mean(dim=1, keepdim=True).sqrt().clamp_min(1.0)
            scores[:, self.seen_mask] = selected
        return scores.detach()

    def _consolidated_offsets(self, features: torch.Tensor, vector: torch.Tensor | None) -> torch.Tensor:
        offsets = self._offsets(features)
        if vector is None or self.joint is None or not self.joint.current:
            return offsets
        shared, correction = self.joint.components(vector)
        labels = self.joint.cache['labels']
        scores = shared + correction
        scores = scores - scores.mean(dim=1, keepdim=True)
        scores = scores / scores.square().mean(dim=1, keepdim=True).sqrt().clamp_min(1.0)
        valid = torch.isfinite(scores).all(dim=1, keepdim=True)
        self.joint.diagnostics['nonfinite_scores'].add_((~valid).sum())
        original = offsets[:, labels]
        offsets[:, labels] = torch.where(valid, 0.5 * original + 0.5 * scores, original)
        return offsets

    def reservoir_bytes(self) -> int:
        if not self.rgb:
            return 0
        return sum(t.numel() * t.element_size() for records in self.reservoir for record in records for t in record)

    def _grid_inputs(self, grid: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        coarse = F.avg_pool2d(grid, kernel_size=2, stride=2)
        a = grid[..., 0::2, 0::2]
        b = grid[..., 0::2, 1::2]
        c = grid[..., 1::2, 0::2]
        d = grid[..., 1::2, 1::2]
        detail = torch.cat(((a - b + c - d) / 4.0, (a + b - c - d) / 4.0, (a - b - c + d) / 4.0), dim=1)
        if self.unsigned_detail_control:
            detail = detail.abs()
        if self.detail_zeroed:
            detail = torch.zeros_like(detail)
        return coarse, detail

    def _insert(self, grid: torch.Tensor, features: torch.Tensor, y: torch.Tensor, vector: torch.Tensor | None = None) -> None:
        if vector is not None:
            vector = vector.detach().to(device='cpu', dtype=torch.float16)
        grid = grid.detach().to("cpu")
        features = features.detach().to(device="cpu", dtype=torch.float16)
        for i, label in enumerate(y.tolist()):
            self.reservoir_seen[label] += 1
            seen = self.reservoir_seen[label]
            if len(self.reservoir[label]) < 32:
                slot = len(self.reservoir[label])
            else:
                slot = int(torch.randint(seen, (1,), generator=self.replay_generator).item())
                if slot >= 32:
                    continue
            scale = (grid[i].abs().amax(dim=(1, 2), keepdim=True) / 127.0).clamp_min(1e-6).to(torch.float16)
            quantized = (grid[i] / scale.float()).round().clamp(-127, 127).to(torch.int8)
            record = (quantized, scale, features[i].clone())
            if vector is not None:
                record = record + (vector[i].clone(),)
            if slot == len(self.reservoir[label]):
                self.reservoir[label].append(record)
            else:
                self.reservoir[label][slot] = record

    def _admit_classes(self, y: torch.Tensor) -> None:
        new_classes = [label for label in torch.unique(y).tolist() if self.class_owner[label] < 0]
        if not new_classes:
            return
        if self.active_branch < 0:
            index = len(self.branches)
            with torch.random.fork_rng(devices=[]):
                torch.random.default_generator.manual_seed(self.seed + 4 + index)
                branch = SpatialBranch(self.num_classes)
            branch = branch.to(self.device)
            if bool(self.hparams.get("freeze_spatial_mixer", False)):
                for parameter in branch.mixer.parameters():
                    parameter.requires_grad_(False)
                for parameter in branch.detail.parameters():
                    parameter.requires_grad_(False)
                for parameter in branch.detail_gate.parameters():
                    parameter.requires_grad_(False)
            self.branches.append(branch)
            self.owned_classes.append([])
            self.router_coefficients = torch.cat((self.router_coefficients, torch.zeros(1, 65, device=self.device)))
            self.active_branch = index
            self.optimizer = torch.optim.AdamW(branch.parameters(), lr=0.001)
        for label in new_classes:
            self.class_owner[label] = self.active_branch
            self.owned_classes[self.active_branch].append(label)

    def _router_inputs(self, grid: torch.Tensor, offsets: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, list[torch.Tensor]]:
        coarse, detail = self._grid_inputs(grid)
        embeddings, bases, outputs = [], [], []
        for branch, classes in zip(self.branches, self.owned_classes):
            embedding = branch(coarse, detail)
            normalized = F.normalize(embedding, dim=1, eps=1e-8)
            embeddings.append(torch.cat((normalized, torch.ones(normalized.shape[0], 1, device=self.device)), dim=1))
            bases.append(torch.logsumexp(offsets[:, classes], dim=1))
            outputs.append(branch.output(embedding)[:, classes])
        return torch.stack(embeddings, dim=1), torch.stack(bases, dim=1), outputs

    def _fit_router(self) -> None:
        group_count = len(self.branches)
        self.router_coefficients = torch.zeros(group_count, 65, device=self.device)
        represented = [c for c in range(self.num_classes) if self.reservoir[c]]
        groups = {self.class_owner[c] for c in represented}
        if len(groups) < 2:
            return
        grids, features, targets, weights, vectors = [], [], [], [], []
        for c in represented:
            records = self.reservoir[c][:16]
            for record in records:
                quantized, scale, feature = record[:3]
                if len(record) == 4:
                    vectors.append(record[3])
                grids.append(quantized.float() * scale.float())
                features.append(feature.float())
                targets.append(self.class_owner[c])
                weights.append(1.0 / (len(represented) * len(records)))
        embeddings, bases = [], []
        with torch.no_grad():
            for start in range(0, len(grids), 128):
                grid = torch.stack(grids[start:start + 128]).to(self.device)
                feature = torch.stack(features[start:start + 128]).to(self.device)
                vector = torch.stack(vectors[start:start + 128]).to(self.device, dtype=torch.float32) if vectors else None
                z, base, _ = self._router_inputs(grid, self._consolidated_offsets(feature, vector))
                embeddings.append(z)
                bases.append(base)
            z = torch.cat(embeddings).detach()
            base = torch.cat(bases).detach()
        target = torch.tensor(targets, dtype=torch.long, device=self.device)
        sample_weight = torch.tensor(weights, dtype=torch.float32, device=self.device)
        coefficients = nn.Parameter(torch.zeros(group_count, 65, device=self.device))
        optimizer = torch.optim.LBFGS([coefficients], max_iter=25, max_eval=25)

        def closure() -> torch.Tensor:
            optimizer.zero_grad()
            logits = base + (z * coefficients.unsqueeze(0)).sum(dim=2)
            loss = (F.cross_entropy(logits, target, reduction="none") * sample_weight).sum()
            loss = loss + 0.005 * coefficients.square().sum()
            loss.backward()
            return loss

        try:
            optimizer.step(closure)
            with torch.no_grad():
                logits = base + (z * coefficients.unsqueeze(0)).sum(dim=2)
                objective = (F.cross_entropy(logits, target, reduction="none") * sample_weight).sum()
                objective = objective + 0.005 * coefficients.square().sum()
                if bool(torch.isfinite(coefficients).all().item()) and bool(torch.isfinite(objective).item()):
                    self.router_coefficients = coefficients.detach().clone()
        except RuntimeError:
            pass

    def on_task_start(self, task_id: int) -> None:
        if self.rgb:
            self.active_branch = -1
            self.optimizer = None

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        x = x.to(device=self.device, dtype=torch.float32).reshape(-1, *self.spec.input_shape)
        y = y.to(device=self.device, dtype=torch.long).reshape(-1)
        if x.shape[0] == 0:
            return 0.0
        with torch.no_grad():
            if self.rgb and not self.texture_ready:
                labels, counts = torch.unique(y, return_counts=True)
                self.bootstrap_diagnostics["class_counts"] = dict(zip(labels.tolist(), counts.tolist()))
                self._bootstrap(x)
            features, grid = self._features(x)
            if self.rgb:
                offsets = self._offsets(features)
            else:
                scores = self._scores(features)
                target = F.one_hot(y, self.num_classes).to(scores.dtype)
                loss = float((scores - target).square().mean().item())
        if self.rgb:
            self._admit_classes(y)
            loss = 0.0
            if self.active_branch >= 0:
                classes = self.owned_classes[self.active_branch]
                mapping = torch.full((self.num_classes,), -1, dtype=torch.long, device=self.device)
                mapping[classes] = torch.arange(len(classes), device=self.device)
                local = mapping[y]
                selected = local >= 0
                if bool(selected.any().item()):
                    coarse, detail = self._grid_inputs(grid[selected])
                    branch = self.branches[self.active_branch]
                    embedding = branch(coarse, detail)
                    output = branch.output(embedding)[:, classes]
                    logits = offsets[selected][:, classes] + 2.0 * torch.tanh(output)
                    objective = F.cross_entropy(logits, local[selected])
                    self.optimizer.zero_grad()
                    objective.backward()
                    self.optimizer.step()
                    loss = float(objective.detach().item())
            self._insert(grid, features, y)
        with torch.no_grad():
            for label in torch.unique(y).tolist():
                selected = features[y == label]
                if label not in self.grams:
                    self.grams[label] = torch.zeros(self.blocks, self.feat_dim, self.feat_dim, device=self.device)
                self.counts[label] += selected.shape[0]
                self.sums[label] += selected.sum(dim=0)
                self.grams[label].add_(torch.einsum("nbd,nbe->bde", selected, selected))
            self.updates += 1
            self.dirty = True
            if self.updates % self.refresh_every == 0:
                self._refresh()
        return loss

    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:
        if self.dirty:
            self._refresh()
        x = x.to(device=self.device, dtype=torch.float32).reshape(-1, *self.spec.input_shape)
        if x.shape[0] == 0 or not bool(self.seen_mask.any().item()):
            return torch.zeros(x.shape[0], self.num_classes, device=self.device)
        with torch.no_grad():
            features, grid, vector = self._all_features(x)
            if not self.rgb:
                return self._scores(features).masked_fill(~self.seen_mask.reshape(1, -1), -1.0e4)
            offsets = self._consolidated_offsets(features, vector)
            z, base, outputs = self._router_inputs(grid, offsets)
            router = base + (z * self.router_coefficients.unsqueeze(0)).sum(dim=2)
            group_log_probs = F.log_softmax(router, dim=1)
            scores = torch.full((x.shape[0], self.num_classes), -1.0e4, device=self.device)
            for group, classes in enumerate(self.owned_classes):
                local = offsets[:, classes] + 2.0 * torch.tanh(outputs[group])
                scores[:, classes] = group_log_probs[:, group, None] + F.log_softmax(local, dim=1)
            return scores.masked_fill(~self.seen_mask.reshape(1, -1), -1.0e4)

    def on_task_end(self, task_id: int) -> None:
        if self.dirty:
            self._refresh()
        if self.rgb:
            if self.active_branch >= 0:
                for parameter in self.branches[self.active_branch].parameters():
                    parameter.requires_grad_(False)
                self.active_branch = -1
                self.optimizer = None
            if self.joint is not None:
                self.joint.fit(self.seen_mask)
            if self.branches:
                self._fit_router()


class ChannelShift(nn.Module):
    def __init__(self, identity: bool = False) -> None:
        super().__init__()
        offsets = [(0, 0)] * 4 + [(-2, 0), (2, 0), (0, -2), (0, 2)]
        indices = []
        for channel in range(16):
            source = 2 * (channel % 8) + channel // 8
            dy, dx = (0, 0) if identity else offsets[channel % 8]
            for row in range(4):
                for col in range(4):
                    y, x = row + dy, col + dx
                    indices.append(source * 16 + y * 4 + x if 0 <= y < 4 and 0 <= x < 4 else 256)
        self.register_buffer('indices', torch.tensor(indices, dtype=torch.long))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        flat = x.reshape(x.shape[0], 256)
        padded = torch.cat((flat, flat.new_zeros((flat.shape[0], 1))), dim=1)
        return padded[:, self.indices].reshape(-1, 16, 4, 4)


class BasisGroupedConv(nn.Module):
    def __init__(self, core: nn.Conv2d, seed: int, random_basis: bool) -> None:
        super().__init__()
        self.core = core
        self.coefficients = nn.Parameter(torch.zeros(16, 2, 4))
        if random_basis:
            generator = torch.Generator(device='cpu').manual_seed(seed)
            samples = torch.randn(9, 4, generator=generator)
            basis = torch.linalg.qr(samples, mode='reduced').Q.T.reshape(4, 3, 3)
        else:
            coordinates = torch.tensor([-1.0, 0.0, 1.0])
            horizontal = coordinates.repeat(3, 1)
            center = -torch.ones(3, 3)
            center[1, 1] = 8.0
            basis = torch.stack((torch.ones(3, 3), horizontal, horizontal.T, center))
            basis = basis / basis.flatten(1).norm(dim=1).view(-1, 1, 1)
        self.register_buffer('basis', basis)

    def materialized_weight(self) -> torch.Tensor:
        return self.core.weight + torch.einsum('oib,bhw->oihw', self.coefficients, self.basis)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.conv2d(x, self.materialized_weight(), padding=1, groups=8)


class LocalEvidenceHead(nn.Linear):
    def __init__(self, num_classes: int, seed: int = 0) -> None:
        super().__init__(64, num_classes)
        self.mean_pooling_control = False
        self.linear_descriptor_control = False
        generator = torch.Generator(device='cpu').manual_seed(seed)
        basis = torch.linalg.qr(torch.randn(16, 8, generator=generator), mode='reduced').Q
        self.u = nn.Parameter(basis[:, :4].clone())
        self.v = nn.Parameter(basis[:, 4:].clone())
        self.correlation_coefficients = nn.Parameter(torch.zeros(num_classes, 4, 4))

    def forward(self, activation: torch.Tensor, classes: list[int], return_descriptor: bool = False):
        cells = activation.reshape(activation.shape[0], 16, 2, 2, 2, 2)
        cells = cells.permute(0, 1, 2, 4, 3, 5).reshape(activation.shape[0], 16, 2, 2, 4)
        weights = self.weight[classes].reshape(len(classes), 16, 2, 2)
        values = torch.einsum('ncrsj,kcrs->nkrsj', cells, weights)
        mean = values.mean(dim=-1)
        correction = 0.125 * (torch.logsumexp((values - mean.unsqueeze(-1)) / 0.25, dim=-1) - math.log(4.0))
        if self.mean_pooling_control:
            correction = torch.zeros_like(correction)
        scores = (mean + correction).sum(dim=(-1, -2)) + self.bias[classes]
        projected_u = torch.einsum('ncrsj,cp->nrsjp', cells, self.u)
        projected_v = torch.einsum('ncrsj,cp->nrsjp', cells, self.v)
        mean_u = projected_u.mean(dim=3, keepdim=True)
        mean_v = projected_v.mean(dim=3, keepdim=True)
        if self.linear_descriptor_control:
            descriptor = (mean_u.squeeze(3) + mean_v.squeeze(3)) / math.sqrt(2.0)
        else:
            centered_u = projected_u - mean_u
            centered_v = projected_v - mean_v
            covariance = (centered_u * centered_v).mean(dim=3)
            variance_u = centered_u.square().mean(dim=3)
            variance_v = centered_v.square().mean(dim=3)
            descriptor = covariance / torch.sqrt((variance_u + 0.05) * (variance_v + 0.05))
        descriptor = descriptor.reshape(activation.shape[0], 4, 4)
        scores = scores + torch.einsum('nqp,kqp->nk', descriptor, self.correlation_coefficients[classes])
        correction = correction.sum(dim=(-1, -2))
        if return_descriptor:
            return scores, correction, descriptor.flatten(1)
        return scores, correction


class LocalEvidenceBranch(SpatialBranch):
    def __init__(self, num_classes: int, original_depthwise: bool = False, head_seed: int = 0, identity_shift: bool = False) -> None:
        super().__init__(num_classes)
        if not original_depthwise:
            self.mixer[3] = nn.Conv2d(16, 16, 3, padding=1, groups=8, bias=False)
            self.mixer[4] = nn.Sequential(ChannelShift(identity_shift), nn.Conv2d(16, 16, 1, groups=2, bias=True))
        else:
            self.mixer[4] = nn.Sequential(ChannelShift(identity_shift), self.mixer[4])
        original = self.output
        self.output = LocalEvidenceHead(num_classes, head_seed)
        with torch.no_grad():
            self.output.weight.copy_(original.weight)
            self.output.bias.copy_(original.bias)

    def forward(self, coarse: torch.Tensor, detail: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        projected = self.mixer[0](coarse)
        residual = self.detail(detail)
        gain = 1.0 + torch.tanh(self.detail_gate(coarse))
        projected = torch.cat((projected[:, :4] + gain * residual, projected[:, 4:]), dim=1)
        for layer in list(self.mixer)[1:-2]:
            projected = layer(projected)
        return projected, F.adaptive_avg_pool2d(projected, (2, 2)).flatten(1)


class CandidateLearner(_SpatialLearner):
    def __init__(self, spec: TaskSpec, hparams: dict) -> None:
        super().__init__(spec, hparams)
        self._fitting_router = False
        self.auxiliary_weight = float(hparams.get('auxiliary_weight', 0.25))
        self.correlation_ridge = not bool(hparams.get('mean_only_ridge_control', False))
        self.auxiliary_diagnostics = {'batches': 0, 'eligible_batches': 0, 'successful_batches': 0, 'first_gradient_norms': {}}
        self.pooling_diagnostics = {
            'outputs': torch.zeros((), dtype=torch.int64, device=self.device),
            'correction_abs_sum': torch.zeros((), dtype=torch.float64, device=self.device),
            'saturated_outputs': torch.zeros((), dtype=torch.int64, device=self.device),
        }

    def report_pooling_diagnostics(self) -> dict:
        outputs = int(self.pooling_diagnostics['outputs'].item())
        correction = float(self.pooling_diagnostics['correction_abs_sum'].item())
        saturated = int(self.pooling_diagnostics['saturated_outputs'].item())
        return {'outputs': outputs, 'correction_abs_sum': correction, 'correction_abs_mean': correction / outputs if outputs else 0.0, 'saturated_outputs': saturated, 'saturation_fraction': saturated / outputs if outputs else 0.0}

    def _cross_fitted_loss(self, embedding: torch.Tensor, descriptor: torch.Tensor, local: torch.Tensor, offsets: torch.Tensor, classes: list[int]) -> torch.Tensor | None:
        self.auxiliary_diagnostics['batches'] += 1
        fold_a, fold_b, eligible = [], [], []
        for label in range(len(classes)):
            rows = torch.nonzero(local == label, as_tuple=False).reshape(-1)
            if rows.numel() >= 2:
                eligible.append(label)
                fold_a.append(rows[::2])
                fold_b.append(rows[1::2])
        if len(eligible) < 2:
            return None
        self.auxiliary_diagnostics['eligible_batches'] += 1
        a, b = torch.cat(fold_a), torch.cat(fold_b)
        k = len(eligible)
        mapping = torch.full((len(classes),), -1, dtype=torch.long, device=self.device)
        mapping[eligible] = torch.arange(k, device=self.device)
        targets = mapping[local]
        blocks = [embedding.float()]
        if self.correlation_ridge:
            blocks.append(descriptor.float())
        fits = []
        with torch.no_grad():
            try:
                for support in (a, b):
                    labels = targets[support]
                    counts = torch.bincount(labels, minlength=k).float()
                    weights = counts[labels].reciprocal() / k
                    means, scales, normalized = [], [], []
                    for block in blocks:
                        values = block.detach()[support]
                        mean = (values * weights[:, None]).sum(dim=0)
                        centered = values - mean
                        scale = (weights * centered.square().sum(dim=1)).sum().sqrt().clamp_min(1e-3)
                        means.append(mean)
                        scales.append(scale)
                        normalized.append(centered / scale)
                    design = torch.cat(normalized, dim=1) / math.sqrt(len(blocks))
                    target = F.one_hot(labels, k).float() - 1.0 / k
                    root_weight = weights.sqrt().unsqueeze(1)
                    weighted = root_weight * design
                    weighted_target = root_weight * target
                    dim = design.shape[1]
                    dual = support.numel() < dim
                    if dual:
                        matrix = weighted @ weighted.T + 0.1 * torch.eye(support.numel(), device=self.device)
                        rhs = weighted_target
                    else:
                        matrix = weighted.T @ weighted + 0.1 * torch.eye(dim, device=self.device)
                        rhs = weighted.T @ weighted_target
                    if not bool(torch.isfinite(matrix).all().item()) or not bool(torch.isfinite(rhs).all().item()):
                        return None
                    factor, info = torch.linalg.cholesky_ex(matrix)
                    if bool((info != 0).any().item()):
                        return None
                    coefficients = torch.cholesky_solve(rhs, factor)
                    if dual:
                        coefficients = weighted.T @ coefficients
                    if not bool(torch.isfinite(coefficients).all().item()):
                        return None
                    fits.append((means, scales, coefficients))
            except RuntimeError:
                return None
        eligible_classes = [classes[index] for index in eligible]
        total = embedding.new_zeros(())
        for query, (means, scales, coefficients) in zip((b, a), fits):
            design = torch.cat([(block[query] - mean) / scale for block, mean, scale in zip(blocks, means, scales)], dim=1) / math.sqrt(len(blocks))
            logits = offsets[query][:, eligible_classes] + 2.0 * torch.tanh(design @ coefficients)
            total = total + F.cross_entropy(logits, targets[query], reduction='sum')
        if not bool(torch.isfinite(total).item()):
            return None
        self.auxiliary_diagnostics['successful_batches'] += 1
        return total / (a.numel() + b.numel())

    def _admit_classes(self, y: torch.Tensor) -> None:
        new_classes = [label for label in torch.unique(y).tolist() if self.class_owner[label] < 0]
        if not new_classes:
            return
        if self.active_branch < 0:
            index = len(self.branches)
            with torch.random.fork_rng(devices=[]):
                torch.random.default_generator.manual_seed(self.seed + 4 + index)
                branch = LocalEvidenceBranch(self.num_classes, original_depthwise=bool(self.hparams.get('original_depthwise_control', False)), head_seed=self.seed + 2000 + index, identity_shift=bool(self.hparams.get('identity_shift_control', False)))
            if not bool(self.hparams.get('original_depthwise_control', False)):
                branch.mixer[3] = BasisGroupedConv(branch.mixer[3], self.seed + 1000 + index, bool(self.hparams.get('random_basis_control', False)))
            branch = branch.to(self.device)
            branch.output.mean_pooling_control = bool(self.hparams.get('mean_pooling_control', False))
            branch.output.linear_descriptor_control = bool(self.hparams.get('linear_descriptor_control', False))
            if bool(self.hparams.get('freeze_spatial_mixer', False)):
                for module in (branch.mixer, branch.detail, branch.detail_gate):
                    for parameter in module.parameters():
                        parameter.requires_grad_(False)
            self.branches.append(branch)
            self.owned_classes.append([])
            self.router_coefficients = torch.cat((self.router_coefficients, torch.zeros(1, 65, device=self.device)))
            self.active_branch = index
            self.optimizer = torch.optim.AdamW(branch.parameters(), lr=0.001)
        for label in new_classes:
            self.class_owner[label] = self.active_branch
            self.owned_classes[self.active_branch].append(label)

    def _specialist_scores(self, branch: LocalEvidenceBranch, activation: torch.Tensor, classes: list[int], return_descriptor: bool = False):
        result = branch.output(activation, classes, return_descriptor)
        scores, correction = result[:2]
        with torch.no_grad():
            self.pooling_diagnostics['outputs'].add_(scores.numel())
            self.pooling_diagnostics['correction_abs_sum'].add_(correction.detach().abs().sum(dtype=torch.float64))
            self.pooling_diagnostics['saturated_outputs'].add_((scores.detach().abs() >= 2.0).sum())
        return (scores, result[2]) if return_descriptor else scores

    def _router_inputs(self, grid: torch.Tensor, offsets: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, list[torch.Tensor]]:
        coarse, detail = self._grid_inputs(grid)
        embeddings, bases, outputs = [], [], []
        for branch, classes in zip(self.branches, self.owned_classes):
            activation, embedding = branch(coarse, detail)
            normalized = F.normalize(embedding, dim=1, eps=1e-8)
            embeddings.append(torch.cat((normalized, torch.ones(normalized.shape[0], 1, device=self.device)), dim=1))
            bases.append(torch.logsumexp(offsets[:, classes], dim=1))
            if not self._fitting_router:
                outputs.append(self._specialist_scores(branch, activation, classes))
        return torch.stack(embeddings, dim=1), torch.stack(bases, dim=1), outputs

    def _fit_router(self) -> None:
        self._fitting_router = True
        try:
            super()._fit_router()
        finally:
            self._fitting_router = False

    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:
        if not self.rgb:
            return super().train_step(x, y, task_id)
        x = x.to(device=self.device, dtype=torch.float32).reshape(-1, *self.spec.input_shape)
        y = y.to(device=self.device, dtype=torch.long).reshape(-1)
        if x.shape[0] == 0:
            return 0.0
        with torch.no_grad():
            if not self.texture_ready:
                labels, counts = torch.unique(y, return_counts=True)
                self.bootstrap_diagnostics['class_counts'] = dict(zip(labels.tolist(), counts.tolist()))
                self._bootstrap(x)
            features, grid, vector = self._all_features(x)
            offsets = self._offsets(features)
        self._admit_classes(y)
        loss = 0.0
        if self.active_branch >= 0:
            classes = self.owned_classes[self.active_branch]
            mapping = torch.full((self.num_classes,), -1, dtype=torch.long, device=self.device)
            mapping[classes] = torch.arange(len(classes), device=self.device)
            local = mapping[y]
            selected = local >= 0
            if bool(selected.any().item()):
                coarse, detail = self._grid_inputs(grid[selected])
                branch = self.branches[self.active_branch]
                activation, embedding = branch(coarse, detail)
                output, descriptor = self._specialist_scores(branch, activation, classes, True)
                logits = offsets[selected][:, classes] + 2.0 * torch.tanh(output)
                objective = F.cross_entropy(logits, local[selected])
                if self.auxiliary_weight != 0.0:
                    auxiliary = self._cross_fitted_loss(embedding, descriptor, local[selected], offsets[selected], classes)
                    if auxiliary is not None:
                        if task_id not in self.auxiliary_diagnostics['first_gradient_norms'] and auxiliary.requires_grad:
                            gradients = torch.autograd.grad(auxiliary, (branch.output.u, branch.output.v), retain_graph=True, allow_unused=True)
                            self.auxiliary_diagnostics['first_gradient_norms'][task_id] = [float(g.norm().item()) if g is not None else 0.0 for g in gradients]
                        objective = objective + self.auxiliary_weight * auxiliary
                self.optimizer.zero_grad()
                objective.backward()
                self.optimizer.step()
                loss = float(objective.detach().item())
        self._insert(grid, features, y, vector)
        with torch.no_grad():
            if vector is not None:
                if self.joint is None:
                    self.joint = JointDiscriminant(vector.shape[1], self.num_classes, self.device, self.seed, self.joint_readout)
                self.joint.update(vector, y)
            for label in torch.unique(y).tolist():
                selected_features = features[y == label]
                if label not in self.grams:
                    self.grams[label] = torch.zeros(self.blocks, self.feat_dim, self.feat_dim, device=self.device)
                self.counts[label] += selected_features.shape[0]
                self.sums[label] += selected_features.sum(dim=0)
                self.grams[label].add_(torch.einsum('nbd,nbe->bde', selected_features, selected_features))
            self.updates += 1
            self.dirty = True
            if self.updates % self.refresh_every == 0:
                self._refresh()
        return loss

    def on_task_end(self, task_id: int) -> None:
        if self.rgb and self.active_branch >= 0:
            branch = self.branches[self.active_branch]
            wrapped = branch.mixer[3]
            if isinstance(wrapped, BasisGroupedConv):
                with torch.no_grad():
                    wrapped.core.weight.copy_(wrapped.materialized_weight())
                branch.mixer[3] = wrapped.core
        super().on_task_end(task_id)
'''


def load_candidate(method):
    # Stable module names let torch restore the same classes in a fresh runtime.
    package = 'pick14_' + method
    module = types.ModuleType(package)
    module.__path__ = []
    sys.modules[package] = module
    for name, source in SOURCES[method].items():
        qualified = package + '.' + name
        child = types.ModuleType(qualified)
        child.__package__ = package
        sys.modules[qualified] = child
        setattr(module, name, child)
        exec(compile(source, qualified + '.py', 'exec'), child.__dict__)
    return module.candidate.CandidateLearner


LEARNERS = {method: load_candidate(method) for method in SOURCES}


def jobs():
    for stage in RUN_STAGES:
        if stage not in ('native', 'controls', '50ep'):
            raise ValueError(stage)
        for seed in SEEDS:
            for dataset in DATASETS:
                native_epochs = {'seq-cifar100': 4, 'seq-cifar10': 3, 'seq-mnist': 2}[dataset]
                for method in METHODS:
                    baseline = method in BASELINE_METHODS
                    if stage == 'controls' and (baseline or (dataset == 'seq-mnist' and method in ('exp_0849', 'exp_0863'))):
                        continue
                    variants = CONTROLS[method] if stage == 'controls' else {'full': {}}
                    if PRELIMINARY_SCAN and stage == 'controls':
                        variants = {key: variants[key] for key in SCAN_CONTROLS[method]}
                    for mode, params in variants.items():
                        epochs = 50 if stage == '50ep' else native_epochs
                        if QUICK_SMOKE_TEST:
                            epochs = 2
                        backbone = 'avgrs_compact'
                        if baseline:
                            backbone = 'mlp_100' if dataset == 'seq-mnist' else 'resnet18_bn'
                        yield dict(method=method, dataset=dataset, seed=seed, ablation_mode=mode,
                                   backbone=backbone, epochs_per_task=epochs, buffer_size=500 if baseline else None,
                                   hyperparam_preset='smoke' if QUICK_SMOKE_TEST else ('gold_standard_50ep' if stage == '50ep' else 'avgrs_exact'),
                                   params=params, revision=REVISIONS.get(method, 'pick09'), protocol=1)


def filename(job):
    method = job['method']
    if job['ablation_mode'] != 'full':
        method += '_' + job['ablation_mode']
    memory = job['buffer_size'] or 'native'
    stem = f"{method}_{job['dataset']}_{job['backbone']}_M{memory}_seed{job['seed']}"
    if job['epochs_per_task'] != 50:
        stem += f"_ep{job['epochs_per_task']}"
    return stem


def make_learner(job, meta):
    method = job['method']
    if method in LEARNERS:
        spec = TaskSpec(meta['input_shape'], meta['num_classes'], meta['num_tasks'], str(DEVICE))
        return LEARNERS[method](spec, dict(seed=job['seed'], **job['params']))
    preset = get_baseline_preset(method, job['dataset'], job['buffer_size'],
                                 quick_smoke_test=QUICK_SMOKE_TEST, epochs_override=job['epochs_per_task'])
    model = build_mammoth_backbone(job['backbone'], meta)
    return BaselineCLRunner(method, model, job['dataset'], job['backbone'], meta, preset,
                            job['buffer_size'], DEVICE, job['seed'])


@torch.no_grad()
def evaluate(learner, tasks, tid, meta, baseline):
    model = learner.get_eval_model().eval() if baseline else learner.predict
    cil, til = [0.] * len(tasks), [0.] * len(tasks)
    for index, classes, _, loader in tasks[:tid + 1]:
        labels = torch.tensor(classes, device=DEVICE)
        for x, y in loader:
            x = normalize_batch(x.to(DEVICE), meta['mean'], meta['std'])
            y = y.to(DEVICE)
            scores = model(x)
            if scores.shape != (len(y), meta['num_classes']) or not torch.isfinite(scores).all():
                raise ValueError('Invalid predictions')
            cil[index] += (scores.argmax(1) == y).sum().item()
            til[index] += (labels[scores[:, labels].argmax(1)] == y).sum().item()
        cil[index] /= len(loader.dataset)
        til[index] /= len(loader.dataset)
    return cil, til


def checkpoint(path, state, loader):
    state.update(python_rng=random.getstate(), numpy_rng=np.random.get_state(),
                 torch_rng=torch.get_rng_state(), loader_rng=loader.generator.get_state(),
                 cuda_rng=torch.cuda.get_rng_state() if DEVICE.type == 'cuda' else None)
    atomic_save_checkpoint(path, state)


def train(job, path):
    session_start = time.monotonic()
    seed = job['seed']
    set_seed(seed)
    meta = DATASET_SPECS[job['dataset']]
    baseline = job['method'] in BASELINE_METHODS
    if DEVICE.type == 'cuda':
        torch.cuda.reset_peak_memory_stats()
    if path.exists():
        # Full-object checkpoints contain optimizers, archives and task-specific state.
        state = torch.load(path, weights_only=False)
        if state['job'] != job or state['device'] != str(DEVICE):
            raise ValueError(f'Checkpoint mismatch at {path}. Use the original configuration and device type.')
        learner = state['learner']
        print('Resuming after', len(state['cil']), 'tasks and', state['epoch'], 'epochs')
    else:
        learner = make_learner(job, meta)
        state = dict(job=job, learner=learner, device=str(DEVICE), cil=[], til=[], elapsed=0.,
                     epoch=0, peak=0., scheduler=None)
    previous_seconds = state.get('planning_seconds', state['elapsed'])

    def save_progress(loader):
        state['planning_seconds'] = previous_seconds + time.monotonic() - session_start
        checkpoint(path, state, loader)

    batch_size = learner.preset['batch_size'] if baseline else 32
    tasks, _ = build_mammoth_dataloaders(job['dataset'], DATA_DIR, batch_size, seed=seed,
                                         quick_smoke_test=QUICK_SMOKE_TEST, num_workers=0)
    if 'torch_rng' in state:
        random.setstate(state['python_rng'])
        np.random.set_state(state['numpy_rng'])
        torch.set_rng_state(state['torch_rng'])
        if state['cuda_rng'] is not None:
            torch.cuda.set_rng_state(state['cuda_rng'])
        if state['epoch']:
            tasks[len(state['cil'])][2].generator.set_state(state['loader_rng'])
    for tid, _, loader, _ in tasks[len(state['cil']):]:
        start = time.monotonic()
        if state['epoch'] == 0:
            if baseline:
                if learner.preset['lr_milestones']:
                    learner.optimizer = learner._make_optimizer()
                state['scheduler'] = learner._make_scheduler()
            else:
                learner.on_task_start(tid)
        for epoch in range(state['epoch'], job['epochs_per_task']):
            for x, y in loader:
                if baseline:
                    loss = learner.observe_batch(x, y)
                else:
                    x = normalize_batch(x.to(DEVICE), meta['mean'], meta['std'])
                    loss = learner.train_step(x, y.to(DEVICE), tid)
                if not math.isfinite(loss):
                    raise ValueError('Nonfinite loss')
            if state['scheduler'] is not None:
                state['scheduler'].step()
            state['epoch'] = epoch + 1
            state['elapsed'] += time.monotonic() - start
            if DEVICE.type == 'cuda':
                state['peak'] = max(state['peak'], torch.cuda.max_memory_allocated() / 2**20)
            save_progress(loader)
            start = time.monotonic()
        if not baseline:
            learner.on_task_end(tid)
        cil, til = evaluate(learner, tasks, tid, meta, baseline)
        state['cil'].append(cil)
        state['til'].append(til)
        state.update(epoch=0, scheduler=None, elapsed=state['elapsed'] + time.monotonic() - start)
        if DEVICE.type == 'cuda':
            state['peak'] = max(state['peak'], torch.cuda.max_memory_allocated() / 2**20)
        save_progress(loader)
        print(f"Task {tid+1}/{len(tasks)}  Class-IL {sum(cil)/(tid+1):.2%}")
    diagnostics = {}
    if job['method'] == 'exp_0739':
        diagnostics = learner.memory_report()
    elif job['method'] == 'exp_0787':
        diagnostics = learner.memory_usage()
    elif hasattr(learner, 'auxiliary_diagnostics'):
        diagnostics = {key: value for key, value in learner.auxiliary_diagnostics.items()
                       if isinstance(value, (float, int))}
    return dict(**job, **compute_cl_metrics_pair(state['cil'], state['til']),
                accuracy_matrix_cil=state['cil'], accuracy_matrix_til=state['til'],
                num_params=sum(p.numel() for p in learner.model.parameters()) if baseline else None,
                replay_batch_size=learner.preset['replay_batch_size'] if baseline else None,
                planning_seconds=previous_seconds + time.monotonic() - session_start,
                peak_vram_mb=state['peak'], wall_clock_sec=state['elapsed'],
                extra_diagnostics=dict(learner=diagnostics, device=str(DEVICE), torch_version=str(torch.__version__),
                                       quick_smoke_test=QUICK_SMOKE_TEST, batch_size=batch_size,
                                       preset=learner.preset if baseline else job['params']))


def read_result(path):
    if not path.is_file():
        return None
    try:
        record = json.loads(path.read_text())
        if not all(key in record for key in REQUIRED_JSON_KEYS):
            return None
        size = DATASET_SPECS[record['dataset']]['num_tasks']
        matrices = record['accuracy_matrix_cil'], record['accuracy_matrix_til']
        for matrix in matrices:
            if len(matrix) != size or any(len(row) != size or not all(0 <= v <= 1 for v in row) for row in matrix):
                return None
        metrics = compute_cl_metrics_pair(*matrices)
        if all(record[k] == v for k, v in metrics.items()) and filename(record) == path.stem:
            return record
    except (KeyError, ValueError, TypeError, ZeroDivisionError):
        return None


def write_timings(records):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['job', 'dataset', 'method', 'variant', 'seed', 'epochs', 'seconds', 'minutes', 'device', 'timing_source'])
    for record in sorted(records, key=filename):
        seconds = record.get('planning_seconds', record['wall_clock_sec'])
        source = 'active_session' if 'planning_seconds' in record else 'legacy_training'
        writer.writerow([filename(record), record['dataset'], record['method'], record['ablation_mode'],
                         record['seed'], record['epochs_per_task'], round(seconds, 2), round(seconds / 60, 2),
                         record['extra_diagnostics'].get('device', ''), source])
    atomic_write_text(RESULTS_DIR / 'experiment_times.csv', output.getvalue())


def scan_summary(records):
    by_name = {filename(record): record for record in records}
    lines = ['## Preliminary scan', '',
             'Compare each full method with its strongest completed control. Positive gaps favor the full method.',
             'Wait for every control in a row before selecting a follow-up.', '',
             '| Method | Full accuracy | Best control | Gap pp | Jobs | Minutes |',
             '|---|---:|---|---:|---:|---:|']
    total = 0
    for method in METHODS:
        planned = [job for job in jobs() if job['method'] == method]
        done = [by_name[filename(job)] for job in planned if filename(job) in by_name]
        minutes = sum(r.get('planning_seconds', r['wall_clock_sec']) for r in done) / 60
        total += minutes
        full = next((r for r in done if r['ablation_mode'] == 'full'), None)
        controls = [r for r in done if r['ablation_mode'] != 'full']
        accuracy = f"{full['class_il_avg_acc']:.2%}" if full else 'pending'
        label, gap = 'pending', '—'
        if controls and full:
            best = max(controls, key=lambda r: r['class_il_avg_acc'])
            label = best['ablation_mode']
            gap = f"{100 * (full['class_il_avg_acc'] - best['class_il_avg_acc']):+.2f}"
        lines.append(f'| {method} | {accuracy} | {label} | {gap} | {len(done)}/{len(planned)} | {minutes:.1f} |')
    lines.extend(['', f'Completed scan jobs took approximately {total:.1f} active minutes.', '',
                  '## All saved results', ''])
    return lines


def summarize():
    groups = defaultdict(list)
    for path in RESULTS_DIR.glob('*.json'):
        if path.name == 'queue_status.json':
            continue
        record = read_result(path)
        if record:
            key = tuple(record[k] for k in ('dataset', 'epochs_per_task', 'method', 'ablation_mode'))
            groups[key].append(record)
    records = [r for group in groups.values() for r in group]
    write_timings(records)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['dataset', 'epochs', 'method', 'variant', 'seeds', 'accuracy_pct',
                     'sd_pp', 'bwt_pp', 'forgetting_pp', 'primary_score', 'seconds', 'peak_mb'])
    lines = ['# AVGRS validation results', '', 'Accuracy and sample SD across completed seeds.', '',
             '| Dataset | Epochs | Method | Variant | n | Accuracy % | BWT pp | Forgetting pp | Score |',
             '|---|---:|---|---|---:|---:|---:|---:|---:|']
    if PRELIMINARY_SCAN and SCAN_CONTROLS:
        lines[2:2] = scan_summary(records)
    for key, group in sorted(groups.items()):
        def mean(field):
            return statistics.mean(item[field] for item in group)
        seeds = sorted(r['seed'] for r in group)
        accuracy = 100 * mean('class_il_avg_acc')
        sd = statistics.stdev(100 * r['class_il_avg_acc'] for r in group) if len(group) > 1 else None
        bwt, forgetting = 100 * mean('bwt'), 100 * mean('forgetting')
        score = mean('avgrs_primary_score')
        writer.writerow([*key, seeds, accuracy, sd, bwt, forgetting, score, mean('wall_clock_sec'), mean('peak_vram_mb')])
        estimate = f'{accuracy:.2f}' + (f' ± {sd:.2f}' if sd is not None else '')
        lines.append('| ' + ' | '.join(map(str, key)) + f' | {len(group)} | {estimate} | {bwt:.2f} | {forgetting:.2f} | {score:.6f} |')
    atomic_write_text(RESULTS_DIR / 'summary_table.csv', output.getvalue())
    lines.extend(['', '## Paired Class-IL accuracy differences', '',
                  'Only seeds completed for both arms contribute. Positive values favor the first arm.', '',
                  '| Dataset | Epochs | First arm | Comparator | Seeds | Mean Δ pp | SD pp |',
                  '|---|---:|---|---|---|---:|---:|'])
    for (dataset, epochs, method, variant), group in sorted(groups.items()):
        if variant == 'full' and method != 'exp_0863':
            continue
        first = method
        reference = groups.get((dataset, epochs, first, 'full'), [])
        if variant == 'full':
            group = groups.get((dataset, epochs, 'exp_0849', 'full'), [])
        scores = {r['seed']: r['class_il_avg_acc'] for r in group}
        paired = {r['seed']: 100 * (r['class_il_avg_acc'] - scores[r['seed']])
                  for r in reference if r['seed'] in scores}
        if paired:
            sd = f'{statistics.stdev(paired.values()):.2f}' if len(paired) > 1 else '—'
            other = variant if variant != 'full' else 'exp_0849'
            lines.append(f'| {dataset} | {epochs} | {first} | {other} | {sorted(paired)} | {statistics.mean(paired.values()):+.2f} | {sd} |')
    report = '\n'.join(lines) + '\n'
    atomic_write_text(RESULTS_DIR / 'RESULTS_SUMMARY_TO_SHARE.md', report)
    return report


def run_queue():
    print('Results:', RESULTS_DIR)
    if not RUN_QUEUE:
        print(summarize())
        return
    queue = {filename(job): job for job in jobs()}
    status = {name: 'pending' for name in queue}
    log = RESULTS_DIR / 'queue_status.json'
    print(len(queue), 'jobs')
    for index, (name, job) in enumerate(queue.items(), 1):
        target = RESULTS_DIR / (name + '.json')
        path = CHECKPOINT_DIR / (name + '.pt')
        existing = read_result(target)
        if existing and all(existing.get(k) == v for k, v in job.items()):
            status[name] = 'complete'
            path.unlink(missing_ok=True)
            continue
        print(f'[{index}/{len(queue)}] {name}')
        status[name] = 'running'
        atomic_write_json(log, status)
        try:
            if existing:
                raise ValueError('Result settings differ. Select a separate output root.')
            result = train(job, path)
            print(f"Active time for {name}: {result['planning_seconds']:.1f} seconds")
            atomic_write_json(target, result)
            if read_result(target) != result:
                raise IOError('Result verification failed')
            status[name] = 'complete'
            path.unlink(missing_ok=True)
        except Exception:
            status[name] = traceback.format_exc()
            print(status[name])
        finally:
            atomic_write_json(log, status)
            gc.collect()
            if DEVICE.type == 'cuda':
                torch.cuda.empty_cache()
        summarize()
    atomic_write_json(log, status)
    print(summarize())
    failures = [name for name in status if status[name] != 'complete']
    if failures:
        raise RuntimeError(f'{len(failures)} unfinished jobs. See {log} and rerun to resume.')


def main():
    if not Path(DRIVE_ROOT).parent.is_dir():
        raise RuntimeError(
            "Google Drive is unavailable. Run 'colab drivemount -s avgrs' "
            "for the active session before executing this script."
        )
    for directory in (DATA_DIR, RESULTS_DIR, CHECKPOINT_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    print("Device:", DEVICE)
    run_queue()


if __name__ == "__main__":
    main()
