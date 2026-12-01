"""RTX 3080 runtime resource & sanity guardrails for disposable GPU benchmark runs."""

from __future__ import annotations

import math
import time
from typing import Any

import torch


class GuardrailViolation(RuntimeError):
    """Base exception raised when a candidate violates a benchmark guardrail."""

    def __init__(self, reason: str, status: str = "ABORTED") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class VramLimitExceeded(GuardrailViolation):
    """Raised when GPU VRAM usage exceeds the configured cap fraction."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason=reason, status="ABORTED")


class StepRateTooSlow(GuardrailViolation):
    """Raised when candidate training throughput falls below min_steps_per_sec."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason=reason, status="ABORTED")


class TierTimeoutExceeded(GuardrailViolation):
    """Raised when a benchmark tier exceeds its wall-clock time budget."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason=reason, status="ABORTED")


class InvalidLossError(GuardrailViolation):
    """Raised when train_step returns a non-numeric, NaN, or Inf loss."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason=reason, status="ABORTED")


class InvalidPredictionError(GuardrailViolation):
    """Raised when predict returns wrong shape, non-tensor, or non-finite logits."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason=reason, status="ABORTED")


def check_vram(
    used_bytes: float,
    total_bytes: float,
    vram_cap_fraction: float = 0.80,
) -> float:
    """Validate memory usage ratio against vram_cap_fraction."""
    if total_bytes <= 0:
        raise ValueError(f"total_bytes must be positive, got {total_bytes}")
    ratio = float(used_bytes) / float(total_bytes)
    if ratio > vram_cap_fraction:
        raise VramLimitExceeded(
            f"VRAM cap {vram_cap_fraction * 100:.0f}% exceeded: "
            f"{ratio * 100:.1f}% ({used_bytes}/{total_bytes} bytes)"
        )
    return ratio


def check_step_rate(
    steps: int,
    elapsed_sec: float,
    min_steps_per_sec: float = 1.0,
) -> float:
    """Validate observed steps/sec against min_steps_per_sec."""
    if steps < 0:
        raise ValueError(f"steps must be non-negative, got {steps}")
    if elapsed_sec <= 0.0:
        if steps > 0:
            return float("inf")
        rate = 0.0
    else:
        rate = float(steps) / float(elapsed_sec)
    if rate < min_steps_per_sec:
        raise StepRateTooSlow(
            f"BENCHMARK_TOO_SLOW: step rate {rate:.3f} steps/s < {min_steps_per_sec:.3f} steps/s"
        )
    return rate


def check_timeout(elapsed_sec: float, tier_timeout_sec: float = 120.0) -> float:
    """Validate elapsed tier duration against tier_timeout_sec."""
    if elapsed_sec > tier_timeout_sec:
        raise TierTimeoutExceeded(
            f"BENCHMARK_TIMEOUT: elapsed {elapsed_sec:.2f}s > {tier_timeout_sec:.2f}s"
        )
    return elapsed_sec


def check_loss(loss: Any) -> float:
    """Validate scalar training loss is finite and numeric."""
    if isinstance(loss, bool) or not isinstance(loss, (int, float)):
        raise InvalidLossError(f"Loss must be numeric float, got {type(loss).__name__}")
    fval = float(loss)
    if not math.isfinite(fval):
        raise InvalidLossError(f"Non-finite training loss observed: {fval}")
    return fval


def check_predictions(logits: Any, batch_size: int, num_classes: int) -> None:
    """Validate predicted logits tensor shape and finiteness."""
    if not isinstance(logits, torch.Tensor):
        raise InvalidPredictionError(f"predict() must return torch.Tensor, got {type(logits).__name__}")
    expected = (batch_size, num_classes)
    if tuple(logits.shape) != expected:
        raise InvalidPredictionError(
            f"predict() returned shape {tuple(logits.shape)}, expected {expected}"
        )
    if not bool(torch.isfinite(logits).all().item()):
        raise InvalidPredictionError("predict() returned NaN or Inf logits")


class GuardrailMonitor:
    """Stateful monitor enforcing VRAM cap, step-rate watchdog, timeouts, and sanity checks."""

    def __init__(
        self,
        vram_cap_fraction: float = 0.80,
        min_steps_per_sec: float = 1.0,
        tier_timeout_sec: float = 120.0,
        warmup_batches: int = 50,
    ) -> None:
        if not 0.0 < vram_cap_fraction <= 1.0:
            raise ValueError(f"vram_cap_fraction must be in (0, 1], got {vram_cap_fraction}")
        if min_steps_per_sec <= 0.0:
            raise ValueError(f"min_steps_per_sec must be > 0, got {min_steps_per_sec}")
        if tier_timeout_sec <= 0.0:
            raise ValueError(f"tier_timeout_sec must be > 0, got {tier_timeout_sec}")

        self.vram_cap_fraction = float(vram_cap_fraction)
        self.min_steps_per_sec = float(min_steps_per_sec)
        self.tier_timeout_sec = float(tier_timeout_sec)
        self.warmup_batches = max(1, int(warmup_batches))

        self.tier_start_time = time.monotonic()
        self.peak_vram_mb = 0.0
        self._window_steps = 0
        self._window_elapsed_sec = 0.0
        self._watchdog_checked = False

    def apply_cuda_vram_cap(self) -> None:
        """Apply PyTorch per-process CUDA memory cap when running on GPU."""
        if torch.cuda.is_available():
            torch.cuda.set_per_process_memory_fraction(self.vram_cap_fraction)
            torch.cuda.reset_peak_memory_stats()

    def reset_tier_timer(self, tier_timeout_sec: float | None = None) -> None:
        """Reset wall-clock timer and step-rate watchdog counters at tier start."""
        if tier_timeout_sec is not None:
            self.tier_timeout_sec = float(tier_timeout_sec)
        self.tier_start_time = time.monotonic()
        self._window_steps = 0
        self._window_elapsed_sec = 0.0
        self._watchdog_checked = False

    def check_vram(
        self,
        used_bytes: float | None = None,
        total_bytes: float | None = None,
    ) -> float:
        """Verify current VRAM usage is within vram_cap_fraction."""
        if used_bytes is not None and total_bytes is not None:
            self.peak_vram_mb = max(self.peak_vram_mb, float(used_bytes) / (1024.0 * 1024.0))
            return check_vram(used_bytes, total_bytes, self.vram_cap_fraction)

        if not torch.cuda.is_available():
            return 0.0

        free_b, total_b = torch.cuda.mem_get_info()
        alloc_b = int(torch.cuda.max_memory_allocated())
        used_b = max(alloc_b, int(total_b) - int(free_b))
        self.peak_vram_mb = max(self.peak_vram_mb, used_b / (1024.0 * 1024.0))
        return check_vram(used_b, total_b, self.vram_cap_fraction)

    def check_step_rate(self, steps: int, elapsed_sec: float) -> float:
        """Verify throughput meets min_steps_per_sec."""
        return check_step_rate(steps, elapsed_sec, self.min_steps_per_sec)

    def record_train_step(self, duration_sec: float) -> None:
        """Accumulate step durations and evaluate the step-rate watchdog."""
        self._window_steps += 1
        self._window_elapsed_sec += max(0.0, float(duration_sec))
        self.check_timeout()
        if not self._watchdog_checked and self._window_steps >= self.warmup_batches:
            self._watchdog_checked = True
            self.check_step_rate(self._window_steps, self._window_elapsed_sec)

    def check_timeout(self, elapsed_sec: float | None = None) -> float:
        """Verify elapsed tier time does not exceed tier_timeout_sec."""
        obs = (
            float(elapsed_sec)
            if elapsed_sec is not None
            else (time.monotonic() - self.tier_start_time)
        )
        return check_timeout(obs, self.tier_timeout_sec)

    def check_loss(self, loss: Any) -> float:
        """Verify scalar training loss is finite."""
        return check_loss(loss)

    def check_predictions(self, logits: Any, batch_size: int, num_classes: int) -> None:
        """Verify logits shape and finiteness."""
        check_predictions(logits, batch_size, num_classes)

    def get_peak_vram_mb(self) -> float:
        """Return highest observed GPU VRAM usage in MB (0.0 on CPU)."""
        if torch.cuda.is_available():
            alloc_mb = float(torch.cuda.max_memory_allocated()) / (1024.0 * 1024.0)
            self.peak_vram_mb = max(self.peak_vram_mb, alloc_mb)
        return round(self.peak_vram_mb, 3)
