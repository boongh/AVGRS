"""Pull-based `LeaseWorker` runtime contract with heartbeat & cancellation.

Coordinates the Stage 4.3 lifecycle for any of the four worker roles
(`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, `DISPUTE_REVIEW`):

1. Poll `POST /api/v1/leases/claim` (handling `204 No Content` idle ticks).
2. Run a background `RENEW` heartbeat thread extending `lease_until`.
3. Immediately set `cancel_event` when `RENEW` raises `StageInvalidatedError`
   (`409 STAGE_INVALIDATED` — covering both local rollbacks and Item 15
   transitive ancestor-taint invalidation of stage-advancing leases) or
   `LeaseExpiredError` (`409 LEASE_EXPIRED`), aborting without attempting to
   resurrect the invalidated lease.
4. Enforce the Stage 4.2 failure boundary and Item 18 idempotency safety:
   - `RunnerInfraError` -> graceful `RELEASE` with backoff (`retry_after_sec`).
   - `CandidateExecutionFailure` -> `SUBMIT` empirical failure evidence with
     `Idempotency-Key` (never `RELEASE`).
   - Retrying a `SUBMIT` with the same `Idempotency-Key` and body safely
     replays the committed `2xx` response even if the lease or stage later
     changed (`4xx`/`5xx` responses are never cached).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from http.client import HTTPException
from types import MappingProxyType
from typing import Protocol

from avgrs.client.errors import (
    ApiClientError,
    CandidateExecutionFailure,
    LeaseExpiredError,
    RunnerInfraError,
    StageInvalidatedError,
)
from avgrs.client.http_client import (
    AvgrsClient,
    LeaseReleaseResult,
    LeaseSubmitResult,
    WorkItem,
)
from avgrs.core.types import JsonValue
from avgrs.protocol.schemas import WorkKind

__all__ = [
    "LeaseWorker",
    "SubmissionPayload",
    "WorkHandler",
    "WorkerConfig",
    "WorkerTickResult",
    "WorkerTickStatus",
]


class WorkerTickStatus(StrEnum):
    """Outcome of a single `LeaseWorker.run_once()` iteration."""

    IDLE = "IDLE"
    SUBMITTED = "SUBMITTED"
    RELEASED = "RELEASED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """Configuration for a pull-based `LeaseWorker` instance."""

    work_kind: WorkKind
    worker_id: str
    direction_ids: tuple[str, ...] | None = None
    runner_types: tuple[str, ...] | None = None
    exclude_disputed: bool = False
    requested_ttl_sec: float = 300.0
    renew_interval_sec: float = 60.0
    poll_interval_sec: float = 2.0
    infra_retry_after_sec: float = 30.0

    def __post_init__(self) -> None:
        if not self.worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if self.requested_ttl_sec <= 0:
            raise ValueError("requested_ttl_sec must be positive")
        if self.renew_interval_sec <= 0:
            raise ValueError("renew_interval_sec must be positive")
        if self.poll_interval_sec < 0:
            raise ValueError("poll_interval_sec must be non-negative")
        if self.infra_retry_after_sec < 0:
            raise ValueError("infra_retry_after_sec must be non-negative")


@dataclass(frozen=True, slots=True)
class SubmissionPayload:
    """Gate submission payload produced by a `WorkHandler`.

    `body` contains the flat Stage 5.2 submission fields *excluding*
    `claim_token` (which `LeaseWorker` / `AvgrsClient.submit_lease` attaches
    from the active `WorkItem.lease`).
    """

    body: Mapping[str, JsonValue]
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "body", MappingProxyType(dict(self.body)))


@dataclass(frozen=True, slots=True)
class WorkerTickResult:
    """Structured result from processing one poll/claim cycle."""

    status: WorkerTickStatus
    lease_id: str | None = None
    node_id: str | None = None
    submit_result: LeaseSubmitResult | None = None
    release_result: LeaseReleaseResult | None = None
    error: Exception | None = None


class WorkHandler(Protocol):
    """Callback executing claimed work while observing `cancel_event`.

    Implementations should periodically check `cancel_event.is_set()` and abort
    early if a background `RENEW` heartbeat detects `409 STAGE_INVALIDATED` or
    worker shutdown.

    Error signaling contract:
    - Raise `RunnerInfraError` for host/runner infrastructure faults (`RELEASE`).
    - Raise `CandidateExecutionFailure` for candidate-caused failures (`SUBMIT`).
    """

    def __call__(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> SubmissionPayload: ...


class LeaseWorker:
    """Generic pull-based lease worker with background `RENEW` heartbeats."""

    def __init__(
        self,
        client: AvgrsClient,
        config: WorkerConfig,
        handler: WorkHandler,
    ) -> None:
        self.client: AvgrsClient = client
        self.config: WorkerConfig = config
        self.handler: WorkHandler = handler
        self._stop_event = threading.Event()
        self._active_cancel: threading.Event | None = None

    @property
    def is_stopped(self) -> bool:
        """Whether graceful shutdown has been requested via `stop()`."""
        return self._stop_event.is_set()

    def stop(self) -> None:
        """Signal the polling loop and active heartbeat thread to stop cleanly."""
        self._stop_event.set()
        if cancel := self._active_cancel:
            cancel.set()

    def process_work_item(self, work_item: WorkItem) -> WorkerTickResult:
        """Execute a claimed `WorkItem` under a background `RENEW` heartbeat.

        M3-I contract:
        - Spawns a background daemon heartbeat thread calling
          `client.renew_lease(...)` after at most half the remaining grant,
          capped by `config.renew_interval_sec`.
        - If `renew_lease` raises `StageInvalidatedError` (including Item 15
          transitive ancestor rollback invalidating a stage-advancing lease on
          a tainted descendant) or `LeaseExpiredError`, immediately sets
          `cancel_event`, stops renewing, skips `SUBMIT` and `RELEASE`, and
          returns `WorkerTickStatus.CANCELLED` without attempting to resurrect
          the invalidated lease (fresh work is acquired on a later `CLAIM`
          tick, e.g. after ancestor `Redo`).
        - If `handler` raises `RunnerInfraError`, calls `client.release_lease`
          with `retry_after_sec` (falling back to `config.infra_retry_after_sec`)
          and returns `WorkerTickStatus.RELEASED`.
        - If `handler` raises `CandidateExecutionFailure`, builds an
          `EvidenceRunSubmission` body from `exc.evidence_payload`,
          `exc.output_artifacts`, and `exc.receipt`, submits it via
          `client.submit_lease` with an `Idempotency-Key` (Item 18 safe `2xx`
          replay across retries even if lease/stage later changed), and returns
          `WorkerTickStatus.SUBMITTED`.
        - On normal return, submits `payload.body` via `client.submit_lease`
          with `Idempotency-Key` (Item 18 safe `2xx` replay) and returns
          `WorkerTickStatus.SUBMITTED`.
        - Always stops and joins the heartbeat thread in a `finally` block.
        """
        cancel = threading.Event()
        done = threading.Event()
        error: Exception | None = None
        lease_id, node_id = work_item.lease_id, work_item.node_id

        def heartbeat() -> None:
            nonlocal error
            deadline = work_item.lease_until
            try:
                # The wire supplies absolute Unix deadlines. A logical test
                # clock can live outside the local wall-clock grant window.
                remaining = deadline - time.time()
                logical = (
                    not 0 < remaining <= self.config.requested_ttl_sec
                    and self.client.health().test_clock_enabled
                )
                while not done.is_set() and not cancel.is_set():
                    now = self.client.get_test_clock() if logical else time.time()
                    remaining = deadline - now
                    if remaining <= 0:
                        raise LeaseExpiredError(lease_id=lease_id)
                    interval = min(
                        self.config.renew_interval_sec,
                        min(remaining, self.config.requested_ttl_sec) / 2,
                    )
                    if done.wait(interval) or cancel.is_set():
                        return
                    renewal = self.client.renew_lease(
                        lease_id,
                        claim_token=work_item.claim_token,
                        extend_sec=self.config.requested_ttl_sec,
                    )
                    deadline = renewal.lease_until
            except (ApiClientError, OSError, HTTPException) as exc:
                error = exc
                if isinstance(exc, ApiClientError) and exc.status_code in (401, 403):
                    self.stop()
                cancel.set()

        self._active_cancel = cancel
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        outcome: RunnerInfraError | SubmissionPayload
        try:
            if self.is_stopped:
                return WorkerTickResult(WorkerTickStatus.CANCELLED, lease_id, node_id)
            outcome = self.handler(work_item, cancel)
        except CandidateExecutionFailure as exc:
            outcome = SubmissionPayload(
                {
                    "evidence_payload": dict(exc.evidence_payload),
                    "output_artifacts": [asdict(ref) for ref in exc.output_artifacts],
                    "receipt": dict(exc.receipt) if exc.receipt is not None else None,
                }
            )
        except RunnerInfraError as exc:
            outcome = exc
        except (OSError, HTTPException) as exc:
            outcome = RunnerInfraError(str(exc))
        finally:
            done.set()
            thread.join()
            self._active_cancel = None

        # Never race a renewal with completion or release stale credentials.
        if cancel.is_set() or self.is_stopped:
            return WorkerTickResult(
                WorkerTickStatus.CANCELLED, lease_id, node_id, error=error
            )
        try:
            if isinstance(outcome, RunnerInfraError):
                released = self.client.release_lease(
                    lease_id,
                    claim_token=work_item.claim_token,
                    reason=outcome.reason,
                    retry_after_sec=outcome.retry_after_sec
                    or self.config.infra_retry_after_sec,
                )
                return WorkerTickResult(
                    WorkerTickStatus.RELEASED,
                    lease_id,
                    node_id,
                    release_result=released,
                    error=outcome,
                )
            submitted = self.client.submit_lease(
                lease_id,
                claim_token=work_item.claim_token,
                payload=outcome.body,
                idempotency_key=outcome.idempotency_key,
            )
            return WorkerTickResult(
                WorkerTickStatus.SUBMITTED, lease_id, node_id, submit_result=submitted
            )
        except (StageInvalidatedError, LeaseExpiredError) as exc:
            return WorkerTickResult(
                WorkerTickStatus.CANCELLED, lease_id, node_id, error=exc
            )

    def run_once(self) -> WorkerTickResult:
        """Claim at most one lease and process it (or return `IDLE` on HTTP 204)."""
        cfg = self.config
        item = self.client.claim_lease(
            work_kind=cfg.work_kind,
            worker_id=cfg.worker_id,
            direction_ids=cfg.direction_ids,
            runner_types=cfg.runner_types,
            exclude_disputed=cfg.exclude_disputed,
            requested_ttl_sec=cfg.requested_ttl_sec,
        )
        if item is None:
            return WorkerTickResult(WorkerTickStatus.IDLE)
        return self.process_work_item(item)

    def run_forever(
        self,
        *,
        max_iterations: int | None = None,
    ) -> tuple[WorkerTickResult, ...]:
        """Loop `run_once()` until `stop()` or `max_iterations` is reached.

        Sleeps up to `config.poll_interval_sec` via `self._stop_event.wait(...)`
        after `IDLE` ticks so `stop()` wakes the loop immediately.
        """
        results: list[WorkerTickResult] = []
        while not self.is_stopped and (
            max_iterations is None or len(results) < max_iterations
        ):
            tick = self.run_once()
            results.append(tick)
            if tick.status is WorkerTickStatus.IDLE and len(results) != max_iterations:
                self._stop_event.wait(self.config.poll_interval_sec)
        return tuple(results)
