"""E2E & unit tests for hidden_benchmark/ (CPU-only with mocked Docker/CUDA).

Covers Dockerfile.gpu isolation, metrics.py CL formulas & edge cases,
guardrails.py VRAM/step-rate/timeout/NaN-shape aborts, tiers/ offline synthetic
execution with baseline CandidateLearner, runner.py telemetry schema, and
daemon.py queue processing + DB update.
"""

from __future__ import annotations

import inspect
import json
import math
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import torch
from conftest import (
    AVGRS_WORKSPACE,
    HIDDEN_BENCHMARK,
    PROJECT_ROOT,
    IsolatedWorkspace,
    get_python_exe,
    import_module_from_path,
)


def _ensure_hb_sys_path() -> None:
    root_str = str(PROJECT_ROOT)
    hb_str = str(HIDDEN_BENCHMARK)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    if hb_str not in sys.path:
        sys.path.insert(0, hb_str)


def test_runner_imports_relative_helpers_from_the_selected_source(tmp_path: Path) -> None:
    from hidden_benchmark import runner

    with patch.dict(sys.modules):
        for version in ("first", "second"):
            src = tmp_path / version
            src.mkdir()
            (src / "interface.py").write_text("class BaseLearner: pass\n")
            (src / "helper.py").write_text(f"VALUE = {version!r}\n")
            candidate = src / "candidate.py"
            candidate.write_text("from src.interface import BaseLearner\nfrom .helper import VALUE\n"
                                 "class CandidateLearner(BaseLearner):\n    value = VALUE\n")
            assert runner._load_candidate_class(candidate).value == version


def _import_hb_module(rel_module: str) -> Any:
    assert HIDDEN_BENCHMARK.is_dir(), f"Missing {HIDDEN_BENCHMARK}; M2 has not landed."
    _ensure_hb_sys_path()
    file_path = HIDDEN_BENCHMARK / (rel_module.replace(".", "/") + ".py")
    return import_module_from_path(f"hidden_benchmark.{rel_module}", file_path, PROJECT_ROOT)


def _find_metrics_callable(metrics_mod: Any) -> Any:
    preferred = (
        "compute_cl_metrics",
        "compute_metrics",
        "evaluate_matrix",
        "calculate_metrics",
        "score_accuracy_matrix",
    )
    for name in preferred:
        fn = getattr(metrics_mod, name, None)
        if callable(fn):
            return fn
    for name, obj in inspect.getmembers(metrics_mod, inspect.isfunction):
        if not name.startswith("_"):
            params = list(inspect.signature(obj).parameters)
            if params:
                return obj
    raise AssertionError(
        f"No public metrics computation function found in {metrics_mod.__file__}"
    )


def _extract_metric(res: Any, aliases: tuple[str, ...]) -> float:
    data = vars(res) if not isinstance(res, dict) and hasattr(res, "__dict__") else res
    assert isinstance(data, dict), f"Expected dict/dataclass metric result, got {type(res)}"
    for key in aliases:
        if key in data and data[key] is not None:
            return float(data[key])
    raise AssertionError(f"Metric keys {aliases} not found in result: {list(data)}")


def test_hidden_benchmark_layout_and_dockerfile_isolation() -> None:
    assert HIDDEN_BENCHMARK.is_dir(), f"Missing {HIDDEN_BENCHMARK}"
    expected_files = [
        "Dockerfile.gpu",
        "daemon.py",
        "runner.py",
        "guardrails.py",
        "metrics.py",
        "tiers/__init__.py",
        "tiers/tier1_split_mnist.py",
        "tiers/tier2_split_cifar10.py",
        "tiers/tier3_hard_cl.py",
    ]
    for rel in expected_files:
        p = HIDDEN_BENCHMARK / rel
        assert p.is_file() and p.stat().st_size > 0, f"Missing or empty {p}"

    dockerfile = (HIDDEN_BENCHMARK / "Dockerfile.gpu").read_text(encoding="utf-8")
    df_lower = dockerfile.lower()
    assert "from " in df_lower, "Dockerfile.gpu must declare a FROM base image"
    assert "torch" in df_lower or "cuda" in df_lower or "pytorch" in df_lower, (
        "Dockerfile.gpu must use a PyTorch/CUDA runtime"
    )
    assert "avgrs_workspace" not in dockerfile, (
        "Dockerfile.gpu must not bake avgrs_workspace into the GPU benchmark image"
    )
    assert ".agents" not in dockerfile, "Dockerfile.gpu must not bake .agents/"
    assert "state.db" not in dockerfile, "Dockerfile.gpu must not bake state.db"
    assert "runner.py" in dockerfile, "Dockerfile.gpu must configure runner.py execution"


def test_metrics_exact_cl_calculations_and_edge_cases() -> None:
    metrics_mod = _import_hb_module("metrics")
    compute_fn = _find_metrics_callable(metrics_mod)

    # Known 3x3 continual-learning accuracy matrix R[task_learned][task_evaluated]
    matrix = [
        [0.95, 0.00, 0.00],
        [0.90, 0.88, 0.00],
        [0.85, 0.82, 0.90],
    ]
    res = compute_fn(matrix)

    avg_acc = _extract_metric(res, ("avg_accuracy", "average_accuracy", "mean_accuracy"))
    bwt = _extract_metric(res, ("bwt", "backward_transfer"))
    forgetting = _extract_metric(res, ("forgetting", "avg_forgetting", "mean_forgetting"))
    primary = _extract_metric(res, ("primary_score", "score"))

    assert avg_acc == pytest.approx((0.85 + 0.82 + 0.90) / 3.0, abs=1e-6)
    assert bwt == pytest.approx(((0.85 - 0.95) + (0.82 - 0.88)) / 2.0, abs=1e-6)
    assert forgetting == pytest.approx(0.08, abs=1e-6)
    assert math.isfinite(primary) and 0.0 < primary <= 1.0, (
        f"primary_score must be finite in (0, 1], got {primary}"
    )

    # Zero-forgetting matrix at identical final accuracy must score >= forgetting matrix
    no_forget_matrix = [
        [0.85, 0.00, 0.00],
        [0.85, 0.82, 0.00],
        [0.85, 0.82, 0.90],
    ]
    res_nf = compute_fn(no_forget_matrix)
    primary_nf = _extract_metric(res_nf, ("primary_score", "score"))
    assert math.isfinite(primary_nf) and 0.0 < primary_nf <= 1.0
    assert primary_nf >= primary

    # Monotonicity check: higher accuracy with zero forgetting must yield strictly higher primary_score
    low_acc_matrix = [
        [0.50, 0.00],
        [0.50, 0.50],
    ]
    high_acc_matrix = [
        [0.90, 0.00],
        [0.90, 0.90],
    ]
    primary_low = _extract_metric(compute_fn(low_acc_matrix), ("primary_score", "score"))
    primary_high = _extract_metric(compute_fn(high_acc_matrix), ("primary_score", "score"))
    assert math.isfinite(primary_low) and 0.0 < primary_low <= 1.0
    assert math.isfinite(primary_high) and 0.0 < primary_high <= 1.0
    assert primary_high > primary_low, (
        f"primary_score must increase with accuracy (0.90 -> {primary_high}, 0.50 -> {primary_low})"
    )

    # 1x1 edge case (no division by zero)
    res_1x1 = compute_fn([[0.92]])
    assert _extract_metric(res_1x1, ("avg_accuracy", "average_accuracy")) == pytest.approx(0.92)
    assert _extract_metric(res_1x1, ("bwt", "backward_transfer")) == pytest.approx(0.0)
    assert _extract_metric(res_1x1, ("forgetting", "avg_forgetting")) == pytest.approx(0.0)
    primary_1x1 = _extract_metric(res_1x1, ("primary_score", "score"))
    assert math.isfinite(primary_1x1) and 0.0 < primary_1x1 <= 1.0

    # Positive backward transfer (old task improves -> positive BWT, forgetting clamped at 0)
    res_pos = compute_fn([[0.70, 0.00], [0.80, 0.85]])
    assert _extract_metric(res_pos, ("bwt", "backward_transfer")) == pytest.approx(0.10, abs=1e-6)
    assert _extract_metric(res_pos, ("forgetting", "avg_forgetting")) == pytest.approx(0.0, abs=1e-6)

    # Invalid matrices must be rejected
    for bad_matrix in (
        [],
        [[0.5, 0.5]],  # non-square
        [[float("nan"), 0.0], [0.5, 0.5]],
        [[1.2, 0.0], [0.5, 0.5]],
        [[-0.1, 0.0], [0.5, 0.5]],
    ):
        with pytest.raises((ValueError, AssertionError)):
            compute_fn(bad_matrix)


def test_guardrails_vram_step_rate_timeout_and_nan(monkeypatch: pytest.MonkeyPatch) -> None:
    guard_mod = _import_hb_module("guardrails")

    # Identify guardrail exception type if exported
    abort_exc_types = tuple(
        obj
        for _, obj in inspect.getmembers(guard_mod, inspect.isclass)
        if issubclass(obj, Exception)
    )
    caught_excs = abort_exc_types + (RuntimeError, ValueError, TimeoutError, AssertionError)

    # Locate monitor/guard class or functional checkers
    guard_cls = None
    for name in ("GuardrailMonitor", "RuntimeGuardrails", "Guardrails", "BenchmarkGuardrails"):
        cls = getattr(guard_mod, name, None)
        if inspect.isclass(cls):
            guard_cls = cls
            break

    if guard_cls is not None:
        # Try constructing with standard threshold parameters or defaults
        sig = inspect.signature(guard_cls)
        kwargs: dict[str, Any] = {}
        for pname in sig.parameters:
            if "vram" in pname:
                kwargs[pname] = 0.80
            elif "step" in pname or "rate" in pname:
                kwargs[pname] = 1.0
            elif "timeout" in pname:
                kwargs[pname] = 120.0
        monitor = guard_cls(**kwargs)

        # 1. VRAM cap check (via mocked torch.cuda or direct check method)
        vram_fn = next(
            (
                getattr(monitor, m)
                for m in ("check_vram", "check_memory", "validate_vram")
                if callable(getattr(monitor, m, None))
            ),
            None,
        )
        assert vram_fn is not None, f"Guardrail class {guard_cls.__name__} missing VRAM check"
        vram_sig = list(inspect.signature(vram_fn).parameters)
        if len(vram_sig) >= 2:
            vram_fn(700, 1000)  # 70% OK
            with pytest.raises(caught_excs):
                vram_fn(850, 1000)  # 85% > 80% aborts
        else:
            monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
            monkeypatch.setattr(
                torch.cuda,
                "mem_get_info",
                lambda *a, **kw: (300 * 1024**2, 1000 * 1024**2),
                raising=False,
            )
            monkeypatch.setattr(
                torch.cuda,
                "max_memory_allocated",
                lambda *a, **kw: 700 * 1024**2,
                raising=False,
            )
            vram_fn()
            monkeypatch.setattr(
                torch.cuda,
                "mem_get_info",
                lambda *a, **kw: (100 * 1024**2, 1000 * 1024**2),
                raising=False,
            )
            monkeypatch.setattr(
                torch.cuda,
                "max_memory_allocated",
                lambda *a, **kw: 900 * 1024**2,
                raising=False,
            )
            with pytest.raises(caught_excs):
                vram_fn()

        # 2. Step-rate watchdog & 3. Tier timeout
        step_fn = next(
            (
                getattr(monitor, m)
                for m in ("check_step_rate", "record_step", "step", "tick")
                if callable(getattr(monitor, m, None))
            ),
            None,
        )
        timeout_fn = next(
            (
                getattr(monitor, m)
                for m in ("check_timeout", "check_tier_timeout", "check_time")
                if callable(getattr(monitor, m, None))
            ),
            None,
        )
        assert step_fn is not None, f"Guardrail class {guard_cls.__name__} missing step-rate check"
        assert timeout_fn is not None, f"Guardrail class {guard_cls.__name__} missing timeout check"

        t_sig = list(inspect.signature(timeout_fn).parameters)
        if len(t_sig) >= 1:
            timeout_fn(10.0)
            with pytest.raises(caught_excs):
                timeout_fn(125.0)
        elif len(t_sig) == 0:
            timeout_fn()
            orig_monotonic = time.monotonic
            orig_time = time.time
            orig_perf = time.perf_counter
            monkeypatch.setattr(time, "monotonic", lambda: orig_monotonic() + 200.0)
            monkeypatch.setattr(time, "time", lambda: orig_time() + 200.0)
            monkeypatch.setattr(time, "perf_counter", lambda: orig_perf() + 200.0)
            if callable(getattr(guard_mod, "monotonic", None)):
                monkeypatch.setattr(guard_mod, "monotonic", lambda: orig_monotonic() + 200.0)
            with pytest.raises(caught_excs):
                timeout_fn()
        else:
            raise AssertionError(f"Unsupported timeout_fn signature: {t_sig}")

        s_sig = list(inspect.signature(step_fn).parameters)
        if len(s_sig) >= 2:
            step_fn(50, 10.0)  # 5.0 steps/sec >= 1.0 OK
            with pytest.raises(caught_excs):
                step_fn(1, 10.0)  # 0.1 steps/sec < 1.0
        elif len(s_sig) == 1:
            step_fn(5.0)  # 5.0 steps/sec >= 1.0 OK
            with pytest.raises(caught_excs):
                step_fn(0.1)  # 0.1 steps/sec < 1.0
        else:
            raise AssertionError(
                f"Unsupported step_fn signature {s_sig} on {guard_cls.__name__}; "
                "cannot verify step-rate threshold"
            )

        # 4. NaN loss & prediction shape checks
        loss_fn = next(
            (
                getattr(monitor, m)
                for m in ("check_loss", "validate_loss")
                if callable(getattr(monitor, m, None))
            ),
            None,
        )
        pred_fn = next(
            (
                getattr(monitor, m)
                for m in ("check_predictions", "validate_predictions", "check_shape")
                if callable(getattr(monitor, m, None))
            ),
            None,
        )
        assert loss_fn is not None, f"{guard_cls.__name__} missing loss validation"
        loss_fn(0.42)
        with pytest.raises(caught_excs):
            loss_fn(float("nan"))
        with pytest.raises(caught_excs):
            loss_fn(float("inf"))

        assert pred_fn is not None, f"{guard_cls.__name__} missing prediction shape validation"
        p_sig = list(inspect.signature(pred_fn).parameters)
        if len(p_sig) >= 3:
            pred_fn(torch.zeros(4, 10), 4, 10)
            with pytest.raises(caught_excs):
                pred_fn(torch.zeros(4, 7), 4, 10)
        elif len(p_sig) == 2:
            pred_fn(torch.zeros(4, 10), (4, 10))
            with pytest.raises(caught_excs):
                pred_fn(torch.zeros(4, 7), (4, 10))
        else:
            raise AssertionError(f"Unsupported pred_fn signature {p_sig} on {guard_cls.__name__}")
    else:
        # Functional API fallback
        vram_fn = getattr(guard_mod, "check_vram", None)
        step_fn = getattr(guard_mod, "check_step_rate", None)
        timeout_fn = getattr(guard_mod, "check_timeout", None)
        loss_fn = getattr(guard_mod, "validate_loss", None) or getattr(
            guard_mod, "check_loss", None
        )
        pred_fn = (
            getattr(guard_mod, "check_predictions", None)
            or getattr(guard_mod, "validate_predictions", None)
            or getattr(guard_mod, "check_shape", None)
        )
        assert all(callable(f) for f in (vram_fn, step_fn, timeout_fn, loss_fn, pred_fn)), (
            f"guardrails.py must expose either a GuardrailMonitor class or "
            f"check_vram/check_step_rate/check_timeout/check_loss/check_predictions; "
            f"found {dir(guard_mod)}"
        )
        vram_fn(700, 1000, 0.80)
        with pytest.raises(caught_excs):
            vram_fn(850, 1000, 0.80)
        with pytest.raises(caught_excs):
            step_fn(1, 10.0, 1.0)
        with pytest.raises(caught_excs):
            timeout_fn(130.0, 120.0)
        with pytest.raises(caught_excs):
            loss_fn(float("nan"))
        p_sig = list(inspect.signature(pred_fn).parameters)
        if len(p_sig) >= 3:
            pred_fn(torch.zeros(4, 10), 4, 10)
            with pytest.raises(caught_excs):
                pred_fn(torch.zeros(4, 7), 4, 10)
        elif len(p_sig) == 2:
            pred_fn(torch.zeros(4, 10), (4, 10))
            with pytest.raises(caught_excs):
                pred_fn(torch.zeros(4, 7), (4, 10))
        else:
            raise AssertionError(f"Unsupported pred_fn signature {p_sig}")


def test_tiers_offline_synthetic_with_baseline_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guarantee zero network calls while loading tiers
    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Offline tier test attempted network I/O!")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    ws_dir = AVGRS_WORKSPACE / "workspace"
    iface_mod = import_module_from_path(
        "src.interface", ws_dir / "src" / "interface.py", sys_path_root=ws_dir
    )
    sys.modules["src.interface"] = iface_mod
    cand_mod = import_module_from_path(
        "src.candidate", ws_dir / "src" / "candidate.py", sys_path_root=ws_dir
    )
    learner_cls = next(
        obj
        for _, obj in inspect.getmembers(cand_mod, inspect.isclass)
        if issubclass(obj, iface_mod.BaseLearner)
        and obj is not iface_mod.BaseLearner
        and not inspect.isabstract(obj)
    )

    tier_modules = (
        "tiers.tier1_split_mnist",
        "tiers.tier2_split_cifar10",
        "tiers.tier3_hard_cl",
    )
    for mod_name in tier_modules:
        tmod = _import_hb_module(mod_name)
        loader = next(
            (
                getattr(tmod, fn)
                for fn in ("load_tier", "build_tier", "get_tier", "create_tier")
                if callable(getattr(tmod, fn, None))
            ),
            None,
        )
        assert loader is not None, f"Tier module {mod_name} missing tier builder function"

        sig = inspect.signature(loader)
        call_kw: dict[str, Any] = {}
        if "device" in sig.parameters:
            call_kw["device"] = "cpu"
        if "synthetic" in sig.parameters:
            call_kw["synthetic"] = True
        if "offline" in sig.parameters:
            call_kw["offline"] = True

        tier_obj = loader(**call_kw)
        spec = tier_obj.spec if hasattr(tier_obj, "spec") else tier_obj["spec"]
        assert spec.device == "cpu"
        assert spec.num_tasks >= 2
        assert spec.num_classes >= 2

        learner = learner_cls(spec=spec, hparams={"lr": 0.01})
        tasks = tier_obj.tasks if hasattr(tier_obj, "tasks") else tier_obj["tasks"]
        assert len(tasks) == spec.num_tasks

        # Run baseline learner through task 0
        task0 = tasks[0]
        train_batches = (
            task0.train_loader
            if hasattr(task0, "train_loader")
            else (task0["train"] if isinstance(task0, dict) else task0[0])
        )
        learner.on_task_start(0)
        batch_iter = iter(train_batches)
        x, y = next(batch_iter)
        assert tuple(x.shape[1:]) == tuple(spec.input_shape)
        assert int(y.min()) >= 0 and int(y.max()) < spec.num_classes
        loss = learner.train_step(x, y, 0)
        assert isinstance(loss, float) and math.isfinite(loss)
        preds = learner.predict(x, task_id=0)
        assert preds.shape == (x.shape[0], spec.num_classes)
        learner.on_task_end(0)


def test_runner_cpu_synthetic_telemetry_schema(tmp_path: Path) -> None:
    # Mimic the GPU image's /bench mount, whose name differs from the package.
    bench_mount = tmp_path / "bench"
    shutil.copytree(HIDDEN_BENCHMARK, bench_mount, ignore=shutil.ignore_patterns("__pycache__"))
    runner_path = bench_mount / "runner.py"

    cand_copy = tmp_path / "candidate.py"
    source_dir = AVGRS_WORKSPACE / "workspace" / "src"
    shutil.copyfile(source_dir / "candidate.py", cand_copy)
    shutil.copyfile(source_dir / "interface.py", tmp_path / "interface.py")
    telemetry_out = tmp_path / "telemetry.json"

    proc = subprocess.run(
        [
            get_python_exe(),
            str(runner_path),
            "--exp-id",
            "exp_runner_test",
            "--commit-hash",
            "abc1234",
            "--candidate",
            str(cand_copy),
            "--output",
            str(telemetry_out),
            "--device",
            "cpu",
            "--synthetic",
            "--max-tier",
            "1",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, (
        f"runner.py synthetic CPU run failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert telemetry_out.is_file(), f"runner.py did not write {telemetry_out}"

    tel = json.loads(telemetry_out.read_text(encoding="utf-8"))
    for key in (
        "experiment_id",
        "commit_hash",
        "status",
        "abort_reason",
        "tier_reached",
        "wall_clock_sec",
        "peak_vram_mb",
        "tiers",
    ):
        assert key in tel, f"telemetry.json missing key {key!r}: {tel}"

    assert tel["experiment_id"] == "exp_runner_test"
    assert tel["status"] in {"COMPLETED", "ABORTED", "FAILED"}
    assert isinstance(tel["tier_reached"], int) and tel["tier_reached"] >= 1
    assert "composite_score" in tel and tel["composite_score"] is None
    assert float(tel["wall_clock_sec"]) >= 0.0
    assert float(tel["peak_vram_mb"]) >= 0.0
    assert isinstance(tel["tiers"], dict) and "tier1" in tel["tiers"]
    t1 = tel["tiers"]["tier1"]
    for tkey in ("avg_accuracy", "bwt", "forgetting", "primary_score", "duration_sec", "passed"):
        assert tkey in t1, f"tiers.tier1 missing {tkey!r}: {t1}"
    assert isinstance(t1["passed"], bool)


def test_step_rate_watchdog_fires_every_100_batches() -> None:
    guard_mod = _import_hb_module("guardrails")
    monitor = guard_mod.GuardrailMonitor(min_steps_per_sec=1.0, tier_timeout_sec=1000.0)
    assert monitor.warmup_batches == 100

    # First 100 batches: fast (10 steps/sec) -> passes
    for _ in range(100):
        monitor.record_train_step(0.1)

    # Next 99 batches: slow (0.5 steps/sec) -> not checked until batch 200
    for _ in range(99):
        monitor.record_train_step(2.0)

    # Batch 200 triggers the second 100-batch window check and aborts
    with pytest.raises(guard_mod.StepRateTooSlow):
        monitor.record_train_step(2.0)


def test_daemon_end_to_end_mocked_docker_isolation_and_state_update(
    isolated_avgrs_workspace: IsolatedWorkspace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = isolated_avgrs_workspace
    dataset_dir = (tmp_path / "local datasets").resolve()
    dataset_dir.mkdir()
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]
    init_proc = ws.run_tool("db_cli.py", [*db_prefix, "init"])
    assert init_proc.returncode == 0, init_proc.stderr
    daemon_mod = _import_hb_module("daemon")
    daemon_mod.write_heartbeat(ws.root)

    source = ws.workspace / "src"
    helper = source / "helpers" / "weights.py"
    helper.parent.mkdir()
    helper.write_bytes(b"WEIGHT = 42\n")
    subprocess.run(["git", "-C", str(ws.workspace), "add", "src"], check=True)
    subprocess.run(["git", "-C", str(ws.workspace), "commit", "-m", "Track helper"], check=True)
    expected_candidate = subprocess.check_output(["git", "-C", str(ws.workspace), "show", "HEAD:src/candidate.py"])
    for exp_id in ("exp_d1", "exp_d2"):
        p_prop = ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                exp_id,
                "--title",
                f"Daemon Test {exp_id}",
                "--hypothesis",
                f"Verify mocked docker daemon execution for {exp_id}.",
            ],
        )
        assert p_prop.returncode == 0, p_prop.stderr
        p_stat = ws.run_tool(
            "db_cli.py",
            [*db_prefix, "set-status", "--exp-id", exp_id, "--status", "IMPL_READY"],
        )
        assert p_stat.returncode == 0, p_stat.stderr
        submitted = ws.run_tool("submit_benchmark.py", ["--exp-id", exp_id, "--max-tier", "3", "--force"])
        assert submitted.returncode == 0, submitted.stderr
        job_path = ws.state / "queue" / "pending" / f"{exp_id}.json"
        ticket = json.loads(job_path.read_text(encoding="utf-8"))
        assert ticket["source_entry"] == "src/candidate.py"
        assert ticket["approval_mode"] == "manual"
    helper.unlink()
    (source / "candidate.py").write_text("# Edited after submission", encoding="utf-8")

    live_heartbeat = threading.Event()
    write_heartbeat = daemon_mod.write_heartbeat

    def _record_heartbeat(*args: Any, **kwargs: Any) -> Path:
        path = write_heartbeat(*args, **kwargs)
        if threading.current_thread() != threading.main_thread():
            live_heartbeat.set()
        return path

    monkeypatch.setattr(daemon_mod, "write_heartbeat", _record_heartbeat)
    monkeypatch.setattr(daemon_mod, "_heartbeat_interval", lambda _cfg: 0.01)

    captured_cmds: list[list[str]] = []
    mounted_sources: list[Path] = []
    orig_subprocess_run = subprocess.run

    def _fake_docker_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd_list = [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        if not cmd_list or "docker" not in Path(cmd_list[0]).name.lower():
            return orig_subprocess_run(cmd, *args, **kwargs)
        assert live_heartbeat.wait(3), "Daemon heartbeat must refresh during a benchmark"
        live_heartbeat.clear()
        captured_cmds.append(cmd_list)
        mount = next(arg for arg in cmd_list if arg.endswith(":/candidate:ro"))
        snapshot = Path(mount.removesuffix(":/candidate:ro"))
        mounted_sources.append(snapshot)
        assert (snapshot / "candidate.py").read_bytes() == expected_candidate
        assert (snapshot / "helpers" / "weights.py").read_bytes() == b"WEIGHT = 42\n"
        cmd_str = " ".join(cmd_list)
        exp_id = "exp_d1" if "exp_d1" in cmd_str else "exp_d2"
        art_dir = ws.state / "artifacts" / "experiments" / exp_id
        art_dir.mkdir(parents=True, exist_ok=True)
        tel_path = art_dir / "telemetry.json"

        if exp_id == "exp_d1":
            payload = {
                "experiment_id": "exp_d1",
                "commit_hash": cmd_list[cmd_list.index("--commit-hash") + 1],
                "benchmark_mode": "real",
                "status": "COMPLETED",
                "abort_reason": None,
                "tier_reached": 3,
                "wall_clock_sec": 11.5,
                "peak_vram_mb": 410.0,
                "tiers": {
                    f"tier{tier_id}": {
                        "data_source": source,
                        "pass_threshold": threshold,
                        "epochs_per_task": tier_id + 1,
                        "avg_accuracy": 0.96,
                        "bwt": -0.01,
                        "forgetting": 0.01,
                        "primary_score": 0.95,
                        "duration_sec": 2.5,
                        "passed": True,
                    }
                    for tier_id, (source, threshold) in enumerate(
                        (("mnist", 0.55), ("cifar10", 0.45), ("cifar100", 0.35)), start=1,
                    )
                },
            }
        else:
            payload = {
                "experiment_id": "exp_d2",
                "commit_hash": cmd_list[cmd_list.index("--commit-hash") + 1],
                "benchmark_mode": "real",
                "status": "ABORTED",
                "abort_reason": "VRAM cap 80% exceeded",
                "tier_reached": 1,
                "wall_clock_sec": 4.2,
                "peak_vram_mb": 7200.0,
                "tiers": {
                    "tier1": {
                        "data_source": "mnist",
                        "pass_threshold": 0.55,
                        "epochs_per_task": 2,
                        "avg_accuracy": 0.91,
                        "bwt": -0.02,
                        "forgetting": 0.02,
                        "primary_score": 0.89,
                        "duration_sec": 2.0,
                        "passed": True,
                    }
                },
            }
        from tests.benchmark_payload import runtime_provenance
        payload["provenance"] = runtime_provenance(cmd_list)
        tel_path.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_docker_run)

    daemon_mod.run_once(ws.root, max_jobs=2, data_dir=dataset_dir)
    assert not any(path.exists() for path in mounted_sources)

    # Verify Docker command isolation flags
    assert len(captured_cmds) == 2, f"Expected 2 sequential docker runs, got {len(captured_cmds)}"
    hb_str = str(HIDDEN_BENCHMARK)
    hb_resolved = str(HIDDEN_BENCHMARK.resolve())
    for cmd in captured_cmds:
        joined = " ".join(cmd)
        assert "docker" in Path(cmd[0]).name.lower(), f"Expected docker runtime invocation: {cmd}"
        has_gpus_all = "--gpus=all" in cmd or any(
            cmd[i] == "--gpus" and i + 1 < len(cmd) and cmd[i + 1] == "all"
            for i in range(len(cmd))
        )
        assert has_gpus_all, f"Missing --gpus all / --gpus=all in {joined}"
        assert "--network=none" in joined or ("--network" in cmd and "none" in cmd), (
            f"Missing --network=none in {joined}"
        )
        assert "--read-only" in cmd, f"Missing --read-only in {joined}"
        mount = cmd[cmd.index("--mount") + 1]
        assert mount == f"type=bind,source={dataset_dir},target=/data,readonly"
        assert cmd[cmd.index("--data-dir") + 1] == "/data"
        assert "--synthetic" not in cmd

        mount_specs: list[str] = []
        for idx, tok in enumerate(cmd):
            if tok in ("-v", "--volume", "--mount") and idx + 1 < len(cmd):
                mount_specs.append(cmd[idx + 1])
            elif tok.startswith(("-v=", "--volume=", "--mount=")):
                mount_specs.append(tok.split("=", 1)[1])

        for spec in mount_specs:
            if hb_str in spec or hb_resolved in spec or "hidden_benchmark" in spec:
                spec_lower = spec.lower()
                tail_opts = spec_lower.split(":")[-1].split(",")
                is_ro = (
                    spec_lower.endswith(":ro")
                    or ":ro:" in spec_lower
                    or ":ro," in spec_lower
                    or ",readonly" in spec_lower
                    or "readonly=true" in spec_lower
                    or "ro" in tail_opts
                )
                assert is_ro, (
                    f"hidden_benchmark mount must be read-only (:ro / readonly): {spec!r} in {joined}"
                )

    # Verify heartbeat written & accepted by submit_benchmark
    hb_file = ws.state / "queue" / ".daemon_heartbeat"
    assert hb_file.is_file(), "Daemon must write state/queue/.daemon_heartbeat"
    assert time.time() - hb_file.stat().st_mtime < 30.0

    # Verify jobs moved pending -> done
    assert list((ws.state / "queue" / "pending").glob("*.json")) == []
    assert (ws.state / "queue" / "done" / "exp_d1.json").is_file()
    assert (ws.state / "queue" / "done" / "exp_d2.json").is_file()

    # Verify state.db updated
    with sqlite3.connect(ws.db_path) as conn:
        conn.row_factory = sqlite3.Row
        r1 = dict(conn.execute("SELECT * FROM experiments WHERE exp_id = 'exp_d1'").fetchone())
        r2 = dict(conn.execute("SELECT * FROM experiments WHERE exp_id = 'exp_d2'").fetchone())
    assert r1["status"] == "COMPLETED"
    assert r1["tier_reached"] == 3
    assert r1["primary_score"] == pytest.approx(0.95)
    assert r1["telemetry_path"] == "state/artifacts/experiments/exp_d1/telemetry.json"

    assert r2["status"] == "ABORTED"
    assert r2["tier_reached"] == 1
