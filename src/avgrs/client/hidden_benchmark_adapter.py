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

import hashlib
import json
import re
import subprocess
import tarfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Protocol
from uuid import uuid4

from avgrs.client.errors import CandidateExecutionFailure, RunnerInfraError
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


def _run_container(
    command: Sequence[str],
    timeout_sec: float,
    cancel_event: threading.Event,
    output_dir: Path,
) -> ContainerExecutionResult:
    # Give the disposable container an independent identifier so cancellation
    # stops the actual workload as well as the host-side Docker client.
    name = "avgrs-" + uuid4().hex
    args = [*command[:2], "--name", name, *command[2:]]
    deadline = time.monotonic() + timeout_sec
    try:
        with subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as proc:
            while proc.poll() is None:
                if cancel_event.wait(0.1) or time.monotonic() >= deadline:
                    try:
                        subprocess.run(
                            [command[0], "rm", "-f", name],
                            capture_output=True,
                            timeout=10,
                            check=False,
                        )
                    finally:
                        proc.kill()
                    raise RunnerInfraError("Container cancelled or timed out")
        output = output_dir / "telemetry.json"
        if (
            output.is_symlink()
            or not output.is_file()
            or output.stat().st_size > 10485760
        ):
            raise RunnerInfraError(
                f"Missing or invalid telemetry (exit {proc.returncode})"
            )
        raw = output.read_bytes()
        telemetry = json.loads(raw)
        if not isinstance(telemetry, dict):
            raise RunnerInfraError("Expected telemetry object")
        return ContainerExecutionResult(proc.returncode, telemetry, raw)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RunnerInfraError(f"Container execution failed: {exc}") from exc


def _infrastructure_failure(reason: str) -> bool:
    """Recognize v2 runner errors before publishing any candidate evidence."""
    # runner.py wraps loader failures as "RuntimeError: Unable to load tier ...".
    # Match the runner's prefixes, since a generic exception (e.g. missing a
    # candidate file) or a guardrail abort such as BENCHMARK_OOM is evidence.
    message = re.sub(r"^[A-Za-z]+Error:\s*", "", reason.strip())
    return message.startswith(
        (
            "BENCHMARK_DATA_ERROR",
            "BENCHMARK_ENVIRONMENT_ERROR",
            "BENCHMARK_INFRA_ERROR",
            "Benchmark dataset directory does not exist",
            "Real benchmark mode requires --data-dir",
            "--synthetic cannot be combined with --data-dir",
            "Found no NVIDIA driver",
            "No CUDA GPUs are available",
            "Torch not compiled with CUDA enabled",
            "CUDA driver initialization failed",
        )
    ) or bool(re.match(r"Unable to load tier [0-9]+ data\b", message))


def _validate_telemetry(
    result: ContainerExecutionResult,
    mode: str,
    root: Path,
    entry: str,
    max_tier: int,
    node_id: str,
) -> dict:
    if (
        result.timed_out
        or result.telemetry is None
        or result.returncode in (125, 126, 127, 137)
    ):
        raise RunnerInfraError(
            result.stderr[:300] or "Container did not produce telemetry"
        )
    data = dict(result.telemetry)
    try:
        if json.loads(result.telemetry_bytes) != data:
            raise RunnerInfraError("Inconsistent telemetry bytes")
    except ValueError as exc:
        raise RunnerInfraError("Unreadable telemetry") from exc
    status = data.get("status")
    tiers = data.get("tiers")
    reached = data.get("tier_reached")
    if (
        data.get("experiment_id") != node_id
        or data.get("benchmark_mode") != mode
        or status not in ("COMPLETED", "FAILED", "ABORTED")
        or not isinstance(tiers, dict)
        or type(reached) is not int
        or not 0 <= reached <= max_tier
        or set(tiers) != {f"tier{i}" for i in range(1, reached + 1)}
        or (status == "COMPLETED" and (not reached or result.returncode != 0))
    ):
        raise RunnerInfraError("Invalid telemetry provenance")
    reason = data.get("abort_reason")
    if isinstance(reason, str) and _infrastructure_failure(reason):
        raise RunnerInfraError(reason)
    for i, source in enumerate(("mnist", "cifar10", "cifar100")[:reached], 1):
        tier = tiers[f"tier{i}"]
        if not isinstance(tier, dict) or tier.get("data_source") != (
            "synthetic" if mode == "synthetic" else source
        ):
            raise RunnerInfraError("Incorrect tier data source")
        threshold = tier.get("pass_threshold")
        epochs = tier.get("epochs_per_task")
        if (
            type(threshold) not in (int, float)
            or not 0 <= threshold <= 1
            or type(epochs) is not int
            or epochs < 1
        ):
            raise RunnerInfraError("Invalid tier thresholds")
    if status == "COMPLETED" or reached:
        report = data.get("provenance")
        if (
            not isinstance(report, dict)
            or report.get("loader_version") != 2
            or report.get("source_entry") != entry
        ):
            raise RunnerInfraError("Invalid learner provenance")
        hashes = report.get("source_hashes")
        expected = {
            f"src/{path.relative_to(root).as_posix()}": path
            for path in root.rglob("*.py")
        }
        learner = report.get("learner_file")
        module = str(report.get("learner_module", "")).replace(".", "/")
        if not isinstance(learner, str) or learner not in (
            module + ".py",
            module + "/__init__.py",
        ):
            raise RunnerInfraError("Inconsistent learner module")
        required = {entry, learner, "src/interface.py"}
        if "src/__init__.py" in expected:
            required.add("src/__init__.py")
        if not isinstance(hashes, dict) or not required.issubset(hashes):
            raise RunnerInfraError("Missing source hashes")
        for filename, digest in hashes.items():
            if (
                filename not in expected
                or hashlib.sha256(expected[filename].read_bytes()).hexdigest() != digest
            ):
                raise RunnerInfraError("Incorrect learner source hash")
    # The original GPU image reports metrics at the top level.
    data.setdefault(
        "metrics",
        {
            key: data[key]
            for key in (
                "primary_score",
                "composite_score",
                "wall_clock_sec",
                "peak_vram_mb",
            )
            if key in data
        },
    )
    return data


class HiddenBenchmarkEvidenceClient:
    """HTTP-only Evidence Runner replacing `hidden_benchmark/daemon.py`.

    Communicates strictly via `AvgrsClient` and `LeaseWorker` with zero SQLite
    or filesystem queue access.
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
        ref = work_item.artifact_by_slot(CANDIDATE_BUNDLE_SLOT)
        if ref is None:
            raise RunnerInfraError("Missing candidate bundle")
        staging_dir.mkdir(parents=True, exist_ok=True)
        archive_path = staging_dir / "bundle.tar.gz"
        self.client.download_artifact(ref.sha256, dest=archive_path, verify_sha256=True)
        root = staging_dir / "candidate"
        root.mkdir()
        total = 0
        with tarfile.open(archive_path, "r:gz", stream=True) as archive:
            for index, member in enumerate(archive):
                path = Path(member.name)
                if (
                    not path.parts
                    or ".." in path.parts
                    or path.parts[0] != "src"
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError("Unsafe candidate archive entry")
                total += member.size
                if index >= 10000 or total > 256 * 1024 * 1024:
                    raise ValueError("Expanded candidate bundle exceeds limits")
                archive.extract(member, root, filter="data", set_attrs=False)
        if not (root / "src").is_dir():
            raise ValueError("Bundle must include a src directory")
        return root / "src"

    def build_container_command(
        self,
        *,
        work_item: WorkItem,
        candidate_dir: Path,
        output_dir: Path,
    ) -> list[str]:
        """Build the air-gapped `--network=none --read-only` container command."""
        cfg = self.config
        payload = work_item.node["payload"]
        entry = Path(payload["source_entry"])
        if entry.parts[:1] != ("src",) or ".." in entry.parts or entry.suffix != ".py":
            raise ValueError("Expected a Python source entry under src/")
        bench = (
            cfg.bench_dir or Path(__file__).resolve().parents[3] / "hidden_benchmark"
        )
        mounts = []
        dataset = ["--synthetic"]
        if cfg.data_dir is not None:
            mounts = ["-v", f"{cfg.data_dir.resolve()}:/data:ro"]
            dataset = ["--data-dir", "/data"]
        bundle = work_item.artifact_by_slot(CANDIDATE_BUNDLE_SLOT)
        return [
            cfg.container_runtime,
            "run",
            "--rm",
            "--gpus",
            "all",
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp:size=2g",
            "-v",
            f"{bench.resolve()}:/bench:ro",
            "-v",
            f"{candidate_dir.resolve()}:/candidate:ro",
            "-v",
            f"{output_dir.resolve()}:/out:rw",
            *mounts,
            cfg.gpu_image,
            *dataset,
            "--exp-id",
            work_item.node_id,
            "--commit-hash",
            bundle.sha256 if bundle else work_item.pinned_tx_id,
            "--candidate",
            f"/candidate/{entry.relative_to('src').as_posix()}",
            "--output",
            "/out/telemetry.json",
            "--hparams",
            json.dumps(payload.get("hparams", {})),
            "--max-tier",
            str(payload.get("max_tier", cfg.default_max_tier)),
            "--vram-cap",
            str(cfg.vram_cap_fraction),
            "--min-steps-per-sec",
            str(cfg.min_steps_per_sec),
        ]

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
        4. Validate telemetry provenance (`experiment_id`, `benchmark_mode`, `tiers`,
           `tier_reached`), upload `telemetry_json` via `client.upload_artifact`,
           and either raise `CandidateExecutionFailure` on candidate failure or
           return a `SubmissionPayload` for `EvidenceRunSubmission`.
        """
        payload = work_item.node["payload"]
        tier = payload.get("max_tier", self.config.default_max_tier)
        mode = "synthetic" if self.config.synthetic else "real"
        timeout = sum(self.config.tier_timeout_sec[i] for i in range(1, tier + 1))
        with TemporaryDirectory(prefix="avgrs-") as tmp:
            staging = Path(tmp)
            output = staging / "output"
            output.mkdir()
            try:
                root = self.download_and_verify_bundle(work_item, staging)
                command = self.build_container_command(
                    work_item=work_item, candidate_dir=root, output_dir=output
                )
            except (tarfile.TarError, ValueError, EOFError) as exc:
                raise RunnerInfraError("Invalid candidate archive") from exc
            if cancel_event.is_set():
                raise RunnerInfraError("Cancelled before launch")
            if self.container_runner is not None:
                result = self.container_runner.run(
                    command=command, timeout_sec=timeout, cancel_event=cancel_event
                )
            else:
                result = _run_container(command, timeout, cancel_event, output)
            if cancel_event.is_set():
                raise RunnerInfraError("Cancelled after execution")
            evidence = _validate_telemetry(
                result, mode, root, payload["source_entry"], tier, work_item.node_id
            )
        metadata = self.client.upload_artifact(
            result.telemetry_bytes, media_type="application/json"
        )
        ref = metadata.to_artifact_ref(TELEMETRY_OUTPUT_SLOT)
        receipt = {"returncode": result.returncode, "worker_id": self.config.worker_id}
        if evidence["status"] != "COMPLETED":
            raise CandidateExecutionFailure(
                str(evidence.get("abort_reason") or evidence["status"]),
                evidence,
                output_artifacts=(ref,),
                receipt=receipt,
            )
        return SubmissionPayload(
            {
                "evidence_payload": evidence,
                "output_artifacts": [asdict(ref)],
                "receipt": receipt,
            }
        )

    def run_once(self) -> WorkerTickResult:
        """Claim and process a single GPU `EVIDENCE_RUN` lease over HTTP."""
        return self.build_worker().run_once()

    def run_forever(
        self,
        *,
        max_iterations: int | None = None,
    ) -> tuple[WorkerTickResult, ...]:
        """Poll and process GPU `EVIDENCE_RUN` leases strictly over HTTP."""
        return self.build_worker().run_forever(max_iterations=max_iterations)
