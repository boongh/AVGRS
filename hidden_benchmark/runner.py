"""Disposable GPU/CPU benchmark runner executing tiered continual-learning evaluation."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import math
import os
import sys
import time
import types
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F

_BENCH_ROOT = Path(__file__).resolve().parent
_PROJECT_ROOT = _BENCH_ROOT.parent
for _p in (str(_PROJECT_ROOT), str(_BENCH_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# The GPU image bind-mounts this package as /bench, without its package name.
if _BENCH_ROOT.name != "hidden_benchmark":
    _package_spec = importlib.util.spec_from_file_location(
        "hidden_benchmark", _BENCH_ROOT / "__init__.py",
        submodule_search_locations=[str(_BENCH_ROOT)],
    )
    if _package_spec is None or _package_spec.loader is None:
        raise ImportError(f"Unable to load the benchmark package from {_BENCH_ROOT}")
    _package = importlib.util.module_from_spec(_package_spec)
    sys.modules["hidden_benchmark"] = _package
    _package_spec.loader.exec_module(_package)

from hidden_benchmark.guardrails import GuardrailMonitor, GuardrailViolation
from hidden_benchmark.metrics import compute_cl_metrics
from hidden_benchmark.tiers import (
    TierBenchmark,
    resolve_data_dir,
    tier1_split_mnist,
    tier2_split_cifar10,
    tier3_hard_cl,
)

TIER_LOADERS = {
    1: tier1_split_mnist.load_tier,
    2: tier2_split_cifar10.load_tier,
    3: tier3_hard_cl.load_tier,
}


LOADER_VERSION = 2


def _source_root(candidate_path: Path) -> Path:
    if candidate_path.is_relative_to("/candidate"):
        return Path("/candidate")
    # CPU callers may select a module nested under the snapshot's src/.
    return next(
        (p for p in candidate_path.parents if p.name == "src" and (p / "interface.py").is_file()),
        candidate_path.parent,
    )


def _load_candidate_class(candidate_path: Path) -> type[Any]:
    """Import the snapshot as src, just as the experiment's smoke test does."""
    candidate_path = candidate_path.resolve()
    root = _source_root(candidate_path)
    for name in list(sys.modules):
        if name == "src" or name.startswith("src."):
            del sys.modules[name]
    importlib.invalidate_caches()

    init = root / "__init__.py"
    if init.is_file():
        spec = importlib.util.spec_from_file_location("src", init, submodule_search_locations=[str(root)])
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load package from {init}")
        package = importlib.util.module_from_spec(spec)
        sys.modules["src"] = package
        spec.loader.exec_module(package)
    else:
        # Standalone CPU candidates and namespace packages have no initializer.
        package = types.ModuleType("src")
        package.__path__ = [str(root)]
        sys.modules["src"] = package
        if not (root / "interface.py").is_file() and root != Path("/candidate"):
            fallback = _PROJECT_ROOT / "avgrs_workspace/workspace/src/interface.py"
            spec = importlib.util.spec_from_file_location("src.interface", fallback)
            if spec is None or spec.loader is None:
                raise ImportError(f"Unable to load interface from {fallback}")
            package.interface = importlib.util.module_from_spec(spec)
            sys.modules["src.interface"] = package.interface
            spec.loader.exec_module(package.interface)

    base_cls = importlib.import_module("src.interface").BaseLearner
    parts = candidate_path.relative_to(root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    # __init__ may already have imported and customized the entry module.
    # Re-executing the file would silently discard those changes.
    entry = importlib.import_module(".".join(("src", *parts)))
    if Path(entry.__file__).resolve() != candidate_path:
        raise ImportError(f"Imported entry does not match {candidate_path}")
    if parts == ("candidate",) and package.candidate is not entry:
        raise ImportError("from src import candidate resolves to a different entry")

    def concrete(cls: Any) -> bool:
        return (
            inspect.isclass(cls)
            and issubclass(cls, base_cls)
            and cls is not base_cls
            and not inspect.isabstract(cls)
        )

    # Match tests/smoke_test.py, including aliases such as CandidateLearner = Foo.
    exported = getattr(entry, "CandidateLearner", None)
    if concrete(exported):
        return exported
    for _, cls in inspect.getmembers(entry, inspect.isclass):
        if concrete(cls):
            return cls
    raise TypeError(f"No concrete BaseLearner subclass found in {candidate_path}")


def _runtime_provenance(candidate_path: Path, learner_cls: type[Any]) -> dict[str, Any]:
    """Identify the selected learner and fingerprint the imported source files."""
    root = _source_root(candidate_path.resolve())

    def relative(path: Path) -> str:
        return (Path("src") / path.resolve().relative_to(root)).as_posix()

    hashes = {}
    for name, module in sys.modules.copy().items():
        if name != "src" and not name.startswith("src."):
            continue
        filename = getattr(module, "__file__", None)
        if filename is None:  # namespace package
            continue
        path = Path(filename)
        if name == "src.interface" and not (root / "interface.py").is_file():
            key = "src/interface.py"  # standalone CPU fallback
        else:
            key = relative(path)
        hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()

    entry = relative(candidate_path)
    learner = relative(Path(inspect.getfile(learner_cls)))
    required = {entry, learner, "src/interface.py"}
    if (root / "__init__.py").is_file():
        required.add("src/__init__.py")
    if missing := required.difference(hashes):
        raise ImportError(f"Missing required modules in loaded source: {sorted(missing)}")
    return {
        "loader_version": LOADER_VERSION,
        "source_entry": entry,
        "learner_module": learner_cls.__module__,
        "learner_qualname": learner_cls.__qualname__,
        "learner_file": learner,
        "source_hashes": hashes,
    }


def _evaluate_tier(
    learner_cls: type[Any],
    tier: TierBenchmark,
    hparams: dict[str, Any],
    guardrails: GuardrailMonitor,
) -> dict[str, Any]:
    """Train and evaluate a candidate across all sequential tasks of one tier."""
    guardrails.reset_tier_timer(tier_timeout_sec=tier.timeout_sec)
    t_start = time.monotonic()

    learner = learner_cls(spec=tier.spec, hparams=dict(hparams))
    num_tasks = tier.spec.num_tasks
    accuracy_matrix = [[0.0 for _ in range(num_tasks)] for _ in range(num_tasks)]
    train_loss_curve: list[float] = []
    eval_loss_curve: list[float] = []
    step_durations_ms: list[float] = []

    for task in tier.tasks:
        tid = task.task_id
        learner.on_task_start(tid)

        task_losses: list[float] = []
        for _epoch in range(tier.epochs_per_task):
            for x, y in task.train_loader:
                s0 = time.monotonic()
                raw_loss = learner.train_step(x, y, tid)
                dt = time.monotonic() - s0

                loss_val = guardrails.check_loss(raw_loss)
                guardrails.check_vram()
                guardrails.record_train_step(dt)

                task_losses.append(loss_val)
                step_durations_ms.append(dt * 1000.0)

        learner.on_task_end(tid)
        if task_losses:
            train_loss_curve.append(round(sum(task_losses) / len(task_losses), 6))

        eval_losses: list[float] = []
        for prev_task in tier.tasks[: tid + 1]:
            eval_tid = None if tier.task_agnostic_eval else prev_task.task_id
            correct = 0
            total = 0
            for x_ev, y_ev in prev_task.eval_loader:
                logits = learner.predict(x_ev, task_id=eval_tid)
                guardrails.check_predictions(logits, int(x_ev.shape[0]), tier.spec.num_classes)
                guardrails.check_timeout()

                logits_cpu = logits.detach().cpu()
                y_cpu = y_ev.detach().cpu()
                eval_loss = float(F.cross_entropy(logits_cpu, y_cpu).item())
                if math.isfinite(eval_loss):
                    eval_losses.append(eval_loss)
                preds = logits_cpu.argmax(dim=1)
                correct += int((preds == y_cpu).sum().item())
                total += int(y_cpu.numel())
            accuracy_matrix[tid][prev_task.task_id] = (correct / total) if total > 0 else 0.0

        if eval_losses:
            eval_loss_curve.append(round(sum(eval_losses) / len(eval_losses), 6))

    duration_sec = round(time.monotonic() - t_start, 4)
    cl_metrics = compute_cl_metrics(accuracy_matrix)
    passed = bool(cl_metrics["avg_accuracy"] >= tier.pass_threshold)
    avg_step_ms = (
        round(sum(step_durations_ms) / len(step_durations_ms), 4) if step_durations_ms else 0.0
    )

    return {
        "name": tier.name,
        "data_source": tier.data_source,
        "pass_threshold": tier.pass_threshold,
        "epochs_per_task": tier.epochs_per_task,
        "passed": passed,
        "passed_threshold": passed,
        "avg_accuracy": round(float(cl_metrics["avg_accuracy"]), 6),
        "bwt": round(float(cl_metrics["bwt"]), 6),
        "backward_transfer": round(float(cl_metrics["backward_transfer"]), 6),
        "forgetting": round(float(cl_metrics["forgetting"]), 6),
        "forgetting_rate": round(float(cl_metrics["forgetting_rate"]), 6),
        "primary_score": round(float(cl_metrics["primary_score"]), 6),
        "plasticity_drop_task": cl_metrics["plasticity_drop_task"],
        "avg_step_ms": avg_step_ms,
        "duration_sec": duration_sec,
        "train_loss_curve": train_loss_curve,
        "eval_loss_curve": eval_loss_curve,
        "task_accuracy_matrix": accuracy_matrix,
    }


def run_benchmark(
    *,
    exp_id: str,
    commit_hash: str,
    candidate_path: Path,
    output_path: Path,
    hparams: dict[str, Any] | None = None,
    device: str | None = None,
    synthetic: bool = False,
    max_tier: int = 3,
    vram_cap_fraction: float = 0.25,
    min_steps_per_sec: float = 1.0,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute sequential benchmark tiers and atomically write telemetry.json."""
    chosen_device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    if chosen_device == "cuda":
        chosen_device = f"cuda:{torch.cuda.current_device()}"
    overall_start = time.monotonic()

    guardrails = GuardrailMonitor(
        vram_cap_fraction=vram_cap_fraction,
        min_steps_per_sec=min_steps_per_sec,
        tier_timeout_sec=120.0,
    )
    if chosen_device.startswith("cuda"):
        guardrails.apply_cuda_vram_cap()

    status = "COMPLETED"
    abort_reason: str | None = None
    tier_reached = 0
    tiers_out: dict[str, Any] = {}
    last_primary_score: float | None = None
    provenance = None

    try:
        data_dir = resolve_data_dir(data_dir, synthetic=synthetic)
        learner_cls = _load_candidate_class(candidate_path)
        provenance = _runtime_provenance(candidate_path, learner_cls)
        clamped_max_tier = max(1, min(3, int(max_tier)))
        for tier_id in range(1, clamped_max_tier + 1):
            loader = TIER_LOADERS[tier_id]
            try:
                tier_obj = loader(
                    device=chosen_device,
                    synthetic=synthetic,
                    data_dir=data_dir,
                )
            except torch.cuda.OutOfMemoryError:
                raise
            except Exception as exc:
                raise RuntimeError(f"Unable to load tier {tier_id} data: {exc}") from exc
            tier_res = _evaluate_tier(
                learner_cls=learner_cls,
                tier=tier_obj,
                hparams=hparams or {},
                guardrails=guardrails,
            )
            tiers_out[f"tier{tier_id}"] = tier_res
            tier_reached = tier_id
            if not synthetic:
                last_primary_score = float(tier_res["primary_score"])
            if not tier_res["passed"]:
                break
        # Include imports deferred to training or prediction.
        provenance = _runtime_provenance(candidate_path, learner_cls)
    except torch.cuda.OutOfMemoryError as exc:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        status = "ABORTED"
        abort_reason = f"BENCHMARK_OOM: {exc}"
    except GuardrailViolation as exc:
        status = exc.status
        abort_reason = exc.reason
    except (
        RuntimeError,
        SyntaxError,
        AssertionError,
        ValueError,
        TypeError,
        ImportError,
        OSError,
        ArithmeticError,
        LookupError,
        AttributeError,
    ) as exc:
        status = "FAILED"
        abort_reason = f"{type(exc).__name__}: {exc}"

    composite_score = (
        round((tier_reached - 1) + last_primary_score, 6)
        if not synthetic and tier_reached >= 1 and last_primary_score is not None
        else None
    )

    telemetry = {
        "experiment_id": exp_id,
        "commit_hash": commit_hash,
        "provenance": provenance,
        "benchmark_mode": "synthetic" if synthetic else "real",
        "status": status,
        "abort_reason": abort_reason,
        "tier_reached": tier_reached,
        "primary_score": last_primary_score,
        "composite_score": composite_score,
        "wall_clock_sec": round(time.monotonic() - overall_start, 4),
        "peak_vram_mb": guardrails.get_peak_vram_mb(),
        "tiers": tiers_out,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.parent / f".{output_path.name}.tmp.{os.getpid()}"
    tmp_out.write_text(json.dumps(telemetry, indent=2), encoding="utf-8")
    os.replace(tmp_out, output_path)
    return telemetry


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AVGRS disposable GPU/CPU benchmark runner")
    parser.add_argument("--exp-id", required=True)
    parser.add_argument("--commit-hash", "--commit", dest="commit_hash", default="unknown")
    parser.add_argument("--candidate", default="/candidate/candidate.py")
    parser.add_argument("--output", default="/out/telemetry.json")
    parser.add_argument("--hparams", default="{}")
    parser.add_argument("--device", default=None)
    data_source = parser.add_mutually_exclusive_group(required=True)
    data_source.add_argument(
        "--data-dir", type=Path, help="Local torchvision dataset root for real evaluation"
    )
    data_source.add_argument(
        "--synthetic", action="store_true", help="Run a synthetic pipeline check"
    )
    parser.add_argument("--max-tier", type=int, default=3)
    parser.add_argument("--vram-cap", type=float, default=0.25)
    parser.add_argument("--min-steps-per-sec", type=float, default=1.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    hparams = json.loads(args.hparams)
    if not isinstance(hparams, dict):
        raise SystemExit("--hparams must decode to a JSON object")

    tel = run_benchmark(
        exp_id=args.exp_id,
        commit_hash=args.commit_hash,
        candidate_path=Path(args.candidate),
        output_path=Path(args.output),
        hparams=hparams,
        device=args.device,
        synthetic=bool(args.synthetic),
        max_tier=args.max_tier,
        vram_cap_fraction=args.vram_cap,
        min_steps_per_sec=args.min_steps_per_sec,
        data_dir=args.data_dir,
    )
    print(json.dumps(tel, indent=2))
    return 0 if tel["status"] in {"COMPLETED", "ABORTED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
