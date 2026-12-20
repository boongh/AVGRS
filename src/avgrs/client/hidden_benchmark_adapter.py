"""HTTP-only Evidence Runner adapter replacing `hidden_benchmark/daemon.py`.

Adapts the air-gapped continual-learning GPU Docker runner
(`runner_type="avgrs.official/cl-gpu-docker-v2"`, `exclude_disputed=True`) to
communicate strictly over the AVGRS REST API via `AvgrsClient` and
`LeaseWorker`:

- ZERO `sqlite3` imports or direct database reads/writes.
- ZERO `avgrs_workspace/`, `state/queue/pending/`, or `.daemon_heartbeat`
  filesystem queue coupling.
- Verifies `candidate_bundle` SHA-256 locally *before* unpacking or launching
  any container.
- Pulses HTTP `RENEW` heartbeats via `LeaseWorker` and aborts container runs
  immediately on `409 STAGE_INVALIDATED` (including Item 15 transitive
  ancestor-taint invalidation) without resurrecting the invalidated lease, and
  submits evidence with `Idempotency-Key` for Item 18 safe `2xx` replay.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from avgrs.client.http_client import (
    ArtifactSlotSpec,
    AvgrsClient,
    DirectionMetricSpec,
    DirectionSpec,
    ExecutionProfileSpec,
    WorkItem,
)
from avgrs.client.worker import (
    LeaseWorker,
    SubmissionPayload,
    WorkerConfig,
    WorkerTickResult,
)
from avgrs.core.types import JsonValue, MetricOrder, StageTTLs
from avgrs.protocol.schemas import MetricAggregation, WorkKind

__all__ = [
    "CANDIDATE_BUNDLE_SLOT",
    "DEFAULT_TIER_TIMEOUTS_SEC",
    "HIDDEN_BENCHMARK_EVIDENCE_SCHEMA",
    "HIDDEN_BENCHMARK_RUNNER_TYPE",
    "TELEMETRY_OUTPUT_SLOT",
    "ContainerExecutionResult",
    "ContainerRunner",
    "HiddenBenchmarkConfig",
    "HiddenBenchmarkEvidenceClient",
    "build_hidden_benchmark_direction_spec",
]

HIDDEN_BENCHMARK_RUNNER_TYPE: str = "avgrs.official/cl-gpu-docker-v2"
CANDIDATE_BUNDLE_SLOT: str = "candidate_bundle"
TELEMETRY_OUTPUT_SLOT: str = "telemetry_json"

DEFAULT_TIER_TIMEOUTS_SEC: Mapping[int, float] = MappingProxyType(
    {1: 120.0, 2: 300.0, 3: 600.0}
)

HIDDEN_BENCHMARK_EVIDENCE_SCHEMA: Mapping[str, JsonValue] = MappingProxyType(
    {
        "type": "object",
        "additionalProperties": True,
        "required": [
            "benchmark_mode",
            "status",
            "tier_reached",
            "metrics",
            "tiers",
        ],
        "properties": {
            "benchmark_mode": {"type": "string", "enum": ["real", "synthetic"]},
            "status": {
                "type": "string",
                "enum": ["COMPLETED", "ABORTED", "FAILED"],
            },
            "tier_reached": {"type": "integer", "minimum": 0, "maximum": 3},
            "metrics": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "primary_score": {"type": ["number", "null"]},
                    "composite_score": {"type": ["number", "null"]},
                    "wall_clock_sec": {"type": "number", "minimum": 0.0},
                    "peak_vram_mb": {"type": "number", "minimum": 0.0},
                },
            },
            "tiers": {"type": "object", "additionalProperties": True},
            "abort_reason": {"type": ["string", "null"]},
        },
    }
)


def _default_tier_timeouts() -> Mapping[int, float]:
    return DEFAULT_TIER_TIMEOUTS_SEC


def build_hidden_benchmark_direction_spec(
    *,
    direction_id: str = "continual-learning-gpu-v2",
    allow_self_attestation: bool = False,
    metric_aggregation: MetricAggregation | str | None = None,
) -> DirectionSpec:
    """Build the frozen `DirectionSpec` for `avgrs.official/cl-gpu-docker-v2`."""
    return DirectionSpec(
        direction_id=direction_id,
        title="Continual Learning Air-Gapped GPU Benchmark (v2)",
        description=(
            "Continual learning benchmark executed in air-gapped GPU containers "
            "with verified candidate_bundle artifacts and REVIEWER_LEASE review."
        ),
        hypothesis_schema={
            "type": "object",
            "additionalProperties": True,
            "required": ["title", "source_entry"],
            "properties": {
                "title": {"type": "string", "minLength": 1},
                "source_entry": {"type": "string", "minLength": 1},
                "hparams": {"type": "object", "additionalProperties": True},
                "max_tier": {"type": "integer", "minimum": 1, "maximum": 3},
            },
        },
        verification_rubric=(
            "Audit candidate_bundle for continual-learning interface fidelity, "
            "absence of data leakage, and compliance with resource guardrails."
        ),
        execution_profile=ExecutionProfileSpec(
            runner_type=HIDDEN_BENCHMARK_RUNNER_TYPE,
            input_slots=(
                ArtifactSlotSpec(
                    name=CANDIDATE_BUNDLE_SLOT,
                    media_type="application/gzip",
                    max_bytes=52_428_800,
                    required=True,
                    description="Pinned tar.gz archive of candidate src/ tree.",
                ),
            ),
            evidence_schema=HIDDEN_BENCHMARK_EVIDENCE_SCHEMA,
            output_slots=(
                ArtifactSlotSpec(
                    name=TELEMETRY_OUTPUT_SLOT,
                    media_type="application/json",
                    max_bytes=10_485_760,
                    required=True,
                    description="Host-validated container telemetry.json output.",
                ),
            ),
        ),
        acceptance_criteria={
            "mode": "REVIEWER_LEASE",
            "require_real_benchmark": True,
        },
        indexed_metrics=(
            DirectionMetricSpec(
                name="primary_score",
                pointer="/metrics/primary_score",
                order=MetricOrder.DESC,
                aggregation=metric_aggregation,
            ),
        ),
        stage_ttls=StageTTLs(
            proposal_sec=86400.0,
            verified_sec=86400.0,
            evidenced_sec=86400.0,
        ),
        max_concurrent_leases=1,
        max_lease_ttl=900.0,
        allow_self_attestation=allow_self_attestation,
    )


@dataclass(frozen=True, slots=True)
class HiddenBenchmarkConfig:
    """Configuration for the HTTP-only `HiddenBenchmarkEvidenceClient`."""

    worker_id: str
    runner_type: str = HIDDEN_BENCHMARK_RUNNER_TYPE
    direction_ids: tuple[str, ...] | None = None
    exclude_disputed: bool = True
    data_dir: Path | None = None
    synthetic: bool = False
    container_runtime: str = "docker"
    gpu_image: str = "avgrs-gpu-bench:latest"
    bench_dir: Path | None = None
    vram_cap_fraction: float = 0.25
    min_steps_per_sec: float = 1.0
    default_max_tier: int = 3
    tier_timeout_sec: Mapping[int, float] = field(
        default_factory=_default_tier_timeouts
    )
    requested_ttl_sec: float = 900.0
    renew_interval_sec: float = 60.0
    poll_interval_sec: float = 2.0
    infra_retry_after_sec: float = 60.0

    def __post_init__(self) -> None:
        if not self.worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if self.synthetic and self.data_dir is not None:
            raise ValueError("Choose either data_dir or synthetic=True, not both")
        if not self.synthetic and self.data_dir is None:
            raise ValueError(
                "Real benchmark runs require data_dir; set synthetic=True for "
                "synthetic infrastructure runs"
            )
        object.__setattr__(
            self,
            "tier_timeout_sec",
            MappingProxyType(dict(self.tier_timeout_sec)),
        )


@dataclass(frozen=True, slots=True)
class ContainerExecutionResult:
    """Raw outcome from invoking the air-gapped benchmark container."""

    returncode: int
    telemetry: Mapping[str, JsonValue] | None
    telemetry_bytes: bytes
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    def __post_init__(self) -> None:
        if self.telemetry is not None:
            object.__setattr__(
                self,
                "telemetry",
                MappingProxyType(dict(self.telemetry)),
            )


class ContainerRunner(Protocol):
    """Injectable air-gapped container executor (Docker in prod, stub in tests)."""

    def run(
        self,
        *,
        command: Sequence[str],
        timeout_sec: float,
        cancel_event: threading.Event,
    ) -> ContainerExecutionResult: ...


class HiddenBenchmarkEvidenceClient:
    """HTTP-only Evidence Runner replacing `hidden_benchmark/daemon.py`.

    Communicates strictly via `AvgrsClient` and `LeaseWorker` with zero SQLite
    or filesystem queue access. Operational methods are M3-T
    `NotImplementedError` stubs implemented in M3-I.
    """

    def __init__(
        self,
        client: AvgrsClient,
        config: HiddenBenchmarkConfig,
        *,
        container_runner: ContainerRunner | None = None,
    ) -> None:
        self.client: AvgrsClient = client
        self.config: HiddenBenchmarkConfig = config
        self.container_runner: ContainerRunner | None = container_runner

    @property
    def runner_type(self) -> str:
        """Direction runner type claimed (`avgrs.official/cl-gpu-docker-v2`)."""
        return self.config.runner_type

    @property
    def exclude_disputed(self) -> bool:
        """Whether disputed nodes are skipped when claiming expensive GPU work."""
        return self.config.exclude_disputed

    def build_worker(self) -> LeaseWorker:
        """Build a `LeaseWorker` claiming `EVIDENCE_RUN` for `runner_type`."""
        worker_cfg = WorkerConfig(
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id=self.config.worker_id,
            direction_ids=self.config.direction_ids,
            runner_types=(self.config.runner_type,),
            exclude_disputed=self.config.exclude_disputed,
            requested_ttl_sec=self.config.requested_ttl_sec,
            renew_interval_sec=self.config.renew_interval_sec,
            poll_interval_sec=self.config.poll_interval_sec,
            infra_retry_after_sec=self.config.infra_retry_after_sec,
        )
        return LeaseWorker(self.client, worker_cfg, self.execute)

    def download_and_verify_bundle(
        self,
        work_item: WorkItem,
        staging_dir: Path,
    ) -> Path:
        """Download `candidate_bundle` and verify SHA-256 before container execution.

        M3-I contract:
        - Resolves `CANDIDATE_BUNDLE_SLOT` from `work_item.artifacts`.
        - Streams via `client.download_artifact(ref.sha256, dest=...,
          verify_sha256=True)` and raises `ArtifactIntegrityError` if bytes do
          not match `ref.sha256`.
        - Safely extracts regular files under `staging_dir` (blocking path
          traversal and symlinks) without invoking git or touching any
          workspace queue directory.
        """
        raise NotImplementedError(
            "M3-I: implement HiddenBenchmarkEvidenceClient.download_and_verify_bundle"
        )

    def build_container_command(
        self,
        *,
        work_item: WorkItem,
        candidate_dir: Path,
        output_dir: Path,
    ) -> list[str]:
        """Build the air-gapped `--network=none --read-only` container command."""
        raise NotImplementedError(
            "M3-I: implement HiddenBenchmarkEvidenceClient.build_container_command"
        )

    def execute(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> SubmissionPayload:
        """Run a leased GPU benchmark job end-to-end strictly over HTTP.

        M3-I contract:
        1. Download & SHA-256 verify `candidate_bundle` before running container.
        2. Invoke `container_runner` (or default subprocess Docker runner)
           while `LeaseWorker` pulses `RENEW` heartbeats; terminate early if
           `cancel_event` fires (`409 STAGE_INVALIDATED`, including Item 15
           transitive ancestor-taint invalidation) without resurrecting the
           invalidated lease.
        3. Raise `RunnerInfraError` on Docker/host infra failure (`RELEASE`).
        4. Validate telemetry provenance (`benchmark_mode`, `tiers`,
           `tier_reached`), upload `telemetry_json` via `client.upload_artifact`,
           and either raise `CandidateExecutionFailure` on candidate failure or
           return a `SubmissionPayload` for `EvidenceRunSubmission`.
        """
        raise NotImplementedError(
            "M3-I: implement HiddenBenchmarkEvidenceClient.execute"
        )

    def run_once(self) -> WorkerTickResult:
        """Claim and process a single GPU `EVIDENCE_RUN` lease over HTTP."""
        raise NotImplementedError(
            "M3-I: implement HiddenBenchmarkEvidenceClient.run_once"
        )

    def run_forever(
        self,
        *,
        max_iterations: int | None = None,
    ) -> tuple[WorkerTickResult, ...]:
        """Poll and process GPU `EVIDENCE_RUN` leases strictly over HTTP."""
        raise NotImplementedError(
            "M3-I: implement HiddenBenchmarkEvidenceClient.run_forever"
        )
