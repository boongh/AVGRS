"""Fast computer-verifiable starter Direction contract, runner & verifier.

Defines the pure-stdlib starter Direction `avgrs.official/mini-chess-arena-v1`
for rapid offline swarm simulation and end-to-end verification of:
- `StarterEvidenceRunner` (`EVIDENCE_RUN` lease): downloads & SHA-256 verifies
  `bot_source`, runs a deterministic seeded arena match, uploads
  `match_transcript`, and submits evidence (or raises
  `CandidateExecutionFailure` on candidate error).
- `StarterAcceptanceVerifier` (`ACCEPTANCE_REVIEW` lease): demonstrates
  Stage 4.2 `REVIEWER_LEASE` anti-forgery by enforcing `actor_id` separation
  and independently re-executing the pinned `bot_source` to detect tampered
  metrics or transcripts.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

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
from avgrs.protocol.schemas import AuditVerdict, MetricAggregation, WorkKind

__all__ = [
    "STARTER_EVIDENCE_SCHEMA",
    "STARTER_HYPOTHESIS_SCHEMA",
    "STARTER_INPUT_SLOT",
    "STARTER_OUTPUT_SLOT",
    "STARTER_RUNNER_TYPE",
    "StarterAcceptanceVerifier",
    "StarterEvaluationResult",
    "StarterEvidenceConfig",
    "StarterEvidenceRunner",
    "StarterVerificationDecision",
    "StarterVerifierConfig",
    "build_starter_direction_spec",
]

STARTER_RUNNER_TYPE: str = "avgrs.official/mini-chess-arena-v1"
STARTER_INPUT_SLOT: str = "bot_source"
STARTER_OUTPUT_SLOT: str = "match_transcript"

STARTER_HYPOTHESIS_SCHEMA: Mapping[str, JsonValue] = MappingProxyType(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "summary", "entry_symbol"],
        "properties": {
            "title": {"type": "string", "minLength": 1},
            "summary": {"type": "string", "minLength": 1},
            "entry_symbol": {"type": "string", "minLength": 1},
            "seed": {"type": "integer", "minimum": 0},
        },
    }
)

STARTER_EVIDENCE_SCHEMA: Mapping[str, JsonValue] = MappingProxyType(
    {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "status",
            "win_rate",
            "games_played",
            "avg_plies",
            "seed",
            "transcript_sha256",
        ],
        "properties": {
            "status": {
                "type": "string",
                "enum": ["COMPLETED", "CANDIDATE_FAILED"],
            },
            "win_rate": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "games_played": {"type": "integer", "minimum": 0},
            "avg_plies": {"type": "number", "minimum": 0.0},
            "seed": {"type": "integer", "minimum": 0},
            "transcript_sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
            "failure_reason": {"type": ["string", "null"]},
        },
    }
)


def build_starter_direction_spec(
    *,
    direction_id: str = "mini-chess-arena-v1",
    min_win_rate: float = 0.55,
    allow_self_attestation: bool = False,
    required_evidence_count: int = 1,
    appeal_cooldown_sec: float = 0.0,
    metric_aggregation: MetricAggregation | str | None = None,
) -> DirectionSpec:
    """Build the frozen `DirectionSpec` for `avgrs.official/mini-chess-arena-v1`."""
    return DirectionSpec(
        direction_id=direction_id,
        title="Mini-Chess Deterministic Bot Arena (Starter v1)",
        description=(
            "Fast computer-verifiable starter Direction evaluating pure-Python "
            "mini-chess bots deterministically under REVIEWER_LEASE re-execution."
        ),
        hypothesis_schema=STARTER_HYPOTHESIS_SCHEMA,
        verification_rubric=(
            "Verify bot_source is self-contained pure Python implementing "
            "entry_symbol without network or filesystem side effects."
        ),
        execution_profile=ExecutionProfileSpec(
            runner_type=STARTER_RUNNER_TYPE,
            input_slots=(
                ArtifactSlotSpec(
                    name=STARTER_INPUT_SLOT,
                    media_type="text/x-python",
                    max_bytes=262_144,
                    required=True,
                    description="Candidate mini-chess bot Python source file.",
                ),
            ),
            evidence_schema=STARTER_EVIDENCE_SCHEMA,
            output_slots=(
                ArtifactSlotSpec(
                    name=STARTER_OUTPUT_SLOT,
                    media_type="application/json",
                    max_bytes=1_048_576,
                    required=True,
                    description="Deterministic move-by-move match transcript JSON.",
                ),
            ),
        ),
        acceptance_criteria={
            "mode": "REVIEWER_LEASE",
            "min_win_rate": min_win_rate,
            "require_independent_reexecution": True,
        },
        indexed_metrics=(
            DirectionMetricSpec(
                name="win_rate",
                pointer="/win_rate",
                order=MetricOrder.DESC,
                aggregation=metric_aggregation,
            ),
        ),
        stage_ttls=StageTTLs(
            proposal_sec=3600.0,
            verified_sec=3600.0,
            evidenced_sec=3600.0,
        ),
        appeal_cooldown_sec=appeal_cooldown_sec,
        required_evidence_count=required_evidence_count,
        max_concurrent_leases=required_evidence_count,
        allow_self_attestation=allow_self_attestation,
    )


@dataclass(frozen=True, slots=True)
class StarterEvidenceConfig:
    """Configuration for `StarterEvidenceRunner`."""

    worker_id: str
    runner_type: str = STARTER_RUNNER_TYPE
    direction_ids: tuple[str, ...] | None = None
    exclude_disputed: bool = False
    games_per_match: int = 8
    seed: int = 42
    requested_ttl_sec: float = 120.0
    renew_interval_sec: float = 30.0
    poll_interval_sec: float = 1.0


@dataclass(frozen=True, slots=True)
class StarterVerifierConfig:
    """Configuration for independent `StarterAcceptanceVerifier`."""

    worker_id: str
    actor_id: str
    direction_ids: tuple[str, ...] | None = None
    exclude_disputed: bool = False
    min_win_rate: float = 0.55
    win_rate_tolerance: float = 1e-6
    allow_self_attestation: bool = False
    requested_ttl_sec: float = 120.0
    renew_interval_sec: float = 30.0
    poll_interval_sec: float = 1.0


@dataclass(frozen=True, slots=True)
class StarterEvaluationResult:
    """Deterministic output of running a candidate bot in the mini-chess arena."""

    status: str
    win_rate: float
    games_played: int
    avg_plies: float
    seed: int
    transcript_bytes: bytes
    transcript_sha256: str
    failure_reason: str | None = None

    def to_evidence_payload(self) -> dict[str, JsonValue]:
        """Serialize to a `STARTER_EVIDENCE_SCHEMA`-conformant dictionary."""
        return {
            "status": self.status,
            "win_rate": self.win_rate,
            "games_played": self.games_played,
            "avg_plies": self.avg_plies,
            "seed": self.seed,
            "transcript_sha256": self.transcript_sha256,
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True, slots=True)
class StarterVerificationDecision:
    """Independent re-execution verdict produced by `StarterAcceptanceVerifier`."""

    verdict: AuditVerdict
    reason_code: str | None
    claimed_win_rate: float | None
    recomputed_win_rate: float | None
    tampered_evidence_detected: bool
    review_receipt: Mapping[str, JsonValue]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "review_receipt",
            MappingProxyType(dict(self.review_receipt)),
        )


class StarterEvidenceRunner:
    """Reference fast computer-verifiable Evidence Runner (`EVIDENCE_RUN`).

    Operational methods are M3-T `NotImplementedError` stubs implemented in M3-I.
    """

    def __init__(
        self,
        client: AvgrsClient,
        config: StarterEvidenceConfig,
    ) -> None:
        self.client: AvgrsClient = client
        self.config: StarterEvidenceConfig = config

    @property
    def runner_type(self) -> str:
        """Opaque Direction runner type claimed by this runner."""
        return self.config.runner_type

    def build_worker(self) -> LeaseWorker:
        """Construct a `LeaseWorker` bound to `EVIDENCE_RUN` and `runner_type`."""
        worker_cfg = WorkerConfig(
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id=self.config.worker_id,
            direction_ids=self.config.direction_ids,
            runner_types=(self.config.runner_type,),
            exclude_disputed=self.config.exclude_disputed,
            requested_ttl_sec=self.config.requested_ttl_sec,
            renew_interval_sec=self.config.renew_interval_sec,
            poll_interval_sec=self.config.poll_interval_sec,
        )
        return LeaseWorker(self.client, worker_cfg, self.execute)

    def evaluate_bot(
        self,
        bot_source: bytes,
        *,
        entry_symbol: str,
        seed: int,
        games_per_match: int,
        cancel_event: threading.Event,
    ) -> StarterEvaluationResult:
        """Deterministically evaluate candidate `bot_source` in the starter arena.

        Raises `CandidateExecutionFailure` if candidate code fails to parse,
        raises an exception, or returns illegal moves.
        """
        raise NotImplementedError("M3-I: implement StarterEvidenceRunner.evaluate_bot")

    def execute(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> SubmissionPayload:
        """Download `bot_source`, evaluate deterministically, upload transcript.

        M3-I contract:
        1. Locate `STARTER_INPUT_SLOT` on `work_item` and download with
           `verify_sha256=True`.
        2. Run `evaluate_bot(...)` observing `cancel_event` (aborting promptly
           on Item 15 local or transitive ancestor-taint `409 STAGE_INVALIDATED`
           without resurrecting the invalidated lease).
        3. Upload `match_transcript` via `client.upload_artifact(...)`.
        4. Return `SubmissionPayload` matching `EvidenceRunSubmission` (or
           raise `CandidateExecutionFailure` / `RunnerInfraError`); submitted
           with `Idempotency-Key` for Item 18 safe `2xx` replay.
        """
        raise NotImplementedError("M3-I: implement StarterEvidenceRunner.execute")

    def run_once(self) -> WorkerTickResult:
        """Claim and process a single `EVIDENCE_RUN` work item."""
        raise NotImplementedError("M3-I: implement StarterEvidenceRunner.run_once")


class StarterAcceptanceVerifier:
    """Independent `REVIEWER_LEASE` Acceptance re-verifier (`ACCEPTANCE_REVIEW`).

    Demonstrates Stage 4.2 anti-forgery: an untrusted Evidencer cannot
    self-accept forged metrics. This verifier checks `actor_id` separation,
    downloads pinned input/output artifacts with SHA-256 verification, and
    independently re-executes the deterministic arena match.
    """

    def __init__(
        self,
        client: AvgrsClient,
        config: StarterVerifierConfig,
    ) -> None:
        self.client: AvgrsClient = client
        self.config: StarterVerifierConfig = config

    def build_worker(self) -> LeaseWorker:
        """Construct a `LeaseWorker` bound to `ACCEPTANCE_REVIEW`."""
        worker_cfg = WorkerConfig(
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            worker_id=self.config.worker_id,
            direction_ids=self.config.direction_ids,
            exclude_disputed=self.config.exclude_disputed,
            requested_ttl_sec=self.config.requested_ttl_sec,
            renew_interval_sec=self.config.renew_interval_sec,
            poll_interval_sec=self.config.poll_interval_sec,
        )
        return LeaseWorker(self.client, worker_cfg, self.handle_work_item)

    def verify(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> StarterVerificationDecision:
        """Independently re-execute pinned artifacts and check for tampering.

        M3-I contract:
        1. Enforce `self.config.actor_id != attestation["actor_id"]` unless
           `self.config.allow_self_attestation` is True (failing with
           `reason_code="SELF_ATTESTATION_FORBIDDEN"` or raising
           `ApiClientError` / returning `AuditVerdict.FAIL`).
        2. Download & SHA-256 verify `bot_source` and claimed `match_transcript`.
        3. Independently re-run deterministic evaluation with the claimed
           `seed` and `games_played`.
        4. Reject with `AuditVerdict.FAIL`, `reason_code="TAMPERED_EVIDENCE"`,
           and `tampered_evidence_detected=True` if recomputed `win_rate`
           differs beyond `win_rate_tolerance` or `transcript_sha256` mismatches.
        5. Reject candidate failures (`status == "CANDIDATE_FAILED"`) or scores
           below `min_win_rate`; otherwise return `AuditVerdict.PASS` with a
           signed/structured independent `review_receipt`.
        """
        raise NotImplementedError("M3-I: implement StarterAcceptanceVerifier.verify")

    def handle_work_item(
        self,
        work_item: WorkItem,
        cancel_event: threading.Event,
    ) -> SubmissionPayload:
        """Execute `verify(...)` and wrap result as `AcceptanceReviewSubmission`."""
        raise NotImplementedError(
            "M3-I: implement StarterAcceptanceVerifier.handle_work_item"
        )

    def run_once(self) -> WorkerTickResult:
        """Claim and process a single `ACCEPTANCE_REVIEW` work item."""
        raise NotImplementedError("M3-I: implement StarterAcceptanceVerifier.run_once")
