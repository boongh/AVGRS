"""Pure-stdlib HTTP REST client contract and frozen DTOs for `/api/v1/*`.

Defines immutable request/response DTOs and the `AvgrsClient` interface
covering every Stage 5.2 endpoint in `avgrs.protocol.schemas.ENDPOINT_SPECS`.
Operational methods are documented `NotImplementedError` stubs for M3-T and
will be implemented using pure Python stdlib (`http.client`, `urllib.request`,
`hashlib`, `json`) in M3-I.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import BinaryIO, Self, overload

from avgrs.core.types import (
    ArtifactRef,
    IndexedMetricSpec,
    InformationalRelation,
    JsonValue,
    LineageKind,
    MetricOrder,
    NodeStage,
    PinnedParent,
    StageTTLs,
)
from avgrs.protocol.schemas import (
    DEFAULT_PAGE_LIMIT,
    AuditVerdict,
    DirectionStatus,
    DisputeStatus,
    DisputeVerdict,
    GateSubmitOutcome,
    LineageDirection,
    MetricAggregation,
    WorkKind,
)

__all__ = [
    "AcceptanceInformationalEdge",
    "ArtifactHead",
    "ArtifactMetadata",
    "ArtifactSlotSpec",
    "AvgrsClient",
    "DirectionMetricSpec",
    "DirectionSpec",
    "DisputesSummary",
    "ExecutionProfileSpec",
    "ExternalRefLookupResult",
    "HealthStatus",
    "LeaseHandle",
    "LeaseReleaseResult",
    "LeaseRenewResult",
    "LeaseSubmitResult",
    "MetricAggregation",
    "Page",
    "ProposalInformationalEdge",
    "WorkItem",
]


def _empty_json_map() -> Mapping[str, JsonValue]:
    return MappingProxyType({})


def _default_acceptance_criteria() -> Mapping[str, JsonValue]:
    return MappingProxyType({"mode": "REVIEWER_LEASE"})


# ---------------------------------------------------------------------------
# Frozen Client DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtifactSlotSpec:
    """Named artifact slot declaration inside a Direction `execution_profile`."""

    name: str
    media_type: str
    max_bytes: int
    required: bool = True
    description: str = ""

    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize to the wire `ArtifactSlotSpec` JSON shape."""
        out: dict[str, JsonValue] = {
            "name": self.name,
            "media_type": self.media_type,
            "max_bytes": self.max_bytes,
            "required": self.required,
        }
        if self.description:
            out["description"] = self.description
        return out


@dataclass(frozen=True, slots=True)
class ExecutionProfileSpec:
    """Immutable Direction execution profile (`runner_type`, slots, schema)."""

    runner_type: str
    evidence_schema: Mapping[str, JsonValue]
    input_slots: tuple[ArtifactSlotSpec, ...] = ()
    output_slots: tuple[ArtifactSlotSpec, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "evidence_schema",
            MappingProxyType(dict(self.evidence_schema)),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize to the wire `ExecutionProfile` JSON shape."""
        return {
            "runner_type": self.runner_type,
            "input_slots": [slot.to_dict() for slot in self.input_slots],
            "evidence_schema": dict(self.evidence_schema),
            "output_slots": [slot.to_dict() for slot in self.output_slots],
        }


@dataclass(frozen=True, slots=True)
class DirectionMetricSpec(IndexedMetricSpec):
    """Direction-declared indexed metric with optional Item 17 `aggregation`.

    Subclasses `avgrs.core.types.IndexedMetricSpec` so it remains drop-in
    compatible with core callers while exposing optional multi-evidencer
    aggregation (`"median" | "mean" | "min" | "max"`, server default
    `"median"`). Missing or `null` values are omitted during aggregation
    (never substituted with `0`; metrics absent/null across all payloads stay
    unindexed; even-count `median` is the arithmetic mean of the two middle
    values).
    """

    aggregation: MetricAggregation | str | None = None

    def __post_init__(self) -> None:
        if self.aggregation is not None and not isinstance(
            self.aggregation, MetricAggregation
        ):
            try:
                coerced = MetricAggregation(self.aggregation)
            except ValueError as exc:
                allowed = ", ".join(m.value for m in MetricAggregation)
                raise ValueError(
                    f"Indexed metric aggregation must be one of ({allowed}), "
                    f"got {self.aggregation!r}"
                ) from exc
            object.__setattr__(self, "aggregation", coerced)


@dataclass(frozen=True, slots=True)
class DirectionSpec:
    """Immutable registration contract for a Research Direction (`POST /directions`).

    Enforces Stage 4.2 `REVIEWER_LEASE`-only acceptance criteria and Item 17
    `indexed_metrics` `aggregation` validation at construction time.
    """

    title: str
    hypothesis_schema: Mapping[str, JsonValue]
    verification_rubric: Mapping[str, JsonValue] | str
    execution_profile: ExecutionProfileSpec
    stage_ttls: StageTTLs
    direction_id: str | None = None
    description: str = ""
    acceptance_criteria: Mapping[str, JsonValue] = field(
        default_factory=_default_acceptance_criteria
    )
    indexed_metrics: tuple[IndexedMetricSpec, ...] = ()
    supersedes_direction_id: str | None = None
    appeal_cooldown_sec: float = 0.0
    dispute_ttl: float = 86400.0
    max_void_depth: int = 3
    max_voids_per_node: int = 10
    max_concurrent_leases: int = 1
    max_lease_ttl: float = 900.0
    required_evidence_count: int = 1
    max_structural_parents: int = 2
    allow_self_attestation: bool = False
    metadata: Mapping[str, JsonValue] = field(default_factory=_empty_json_map)

    def __post_init__(self) -> None:
        criteria = dict(self.acceptance_criteria)
        mode = criteria.get("mode", "REVIEWER_LEASE")
        if mode != "REVIEWER_LEASE":
            raise ValueError(
                "DirectionSpec acceptance_criteria.mode must be 'REVIEWER_LEASE' "
                f"(got {mode!r})"
            )
        criteria["mode"] = "REVIEWER_LEASE"
        object.__setattr__(self, "acceptance_criteria", MappingProxyType(criteria))
        object.__setattr__(
            self,
            "hypothesis_schema",
            MappingProxyType(dict(self.hypothesis_schema)),
        )
        if isinstance(self.verification_rubric, Mapping):
            object.__setattr__(
                self,
                "verification_rubric",
                MappingProxyType(dict(self.verification_rubric)),
            )
        for spec in self.indexed_metrics:
            agg = getattr(spec, "aggregation", None)
            if agg is not None and not isinstance(agg, MetricAggregation):
                try:
                    MetricAggregation(agg)
                except ValueError as exc:
                    allowed = ", ".join(m.value for m in MetricAggregation)
                    raise ValueError(
                        f"Indexed metric {spec.name!r} aggregation must be one of "
                        f"({allowed}), got {agg!r}"
                    ) from exc
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_create_payload(self) -> dict[str, JsonValue]:
        """Serialize to the frozen `CreateDirectionRequest` wire schema."""
        rubric: JsonValue = (
            dict(self.verification_rubric)
            if isinstance(self.verification_rubric, Mapping)
            else self.verification_rubric
        )
        metrics: dict[str, JsonValue] = {}
        for spec in self.indexed_metrics:
            entry: dict[str, JsonValue] = {
                "pointer": spec.pointer,
                "order": spec.order.value,
            }
            agg = getattr(spec, "aggregation", None)
            if agg is not None:
                entry["aggregation"] = (
                    agg.value if isinstance(agg, MetricAggregation) else str(agg)
                )
            metrics[spec.name] = entry
        payload: dict[str, JsonValue] = {
            "title": self.title,
            "description": self.description,
            "hypothesis_schema": dict(self.hypothesis_schema),
            "verification_rubric": rubric,
            "execution_profile": self.execution_profile.to_dict(),
            "acceptance_criteria": dict(self.acceptance_criteria),
            "indexed_metrics": metrics,
            "supersedes_direction_id": self.supersedes_direction_id,
            "stage_ttls": {
                "proposal_sec": self.stage_ttls.proposal_sec,
                "verified_sec": self.stage_ttls.verified_sec,
                "evidenced_sec": self.stage_ttls.evidenced_sec,
            },
            "appeal_cooldown_sec": self.appeal_cooldown_sec,
            "dispute_ttl": self.dispute_ttl,
            "max_void_depth": self.max_void_depth,
            "max_voids_per_node": self.max_voids_per_node,
            "max_concurrent_leases": self.max_concurrent_leases,
            "max_lease_ttl": self.max_lease_ttl,
            "required_evidence_count": self.required_evidence_count,
            "max_structural_parents": self.max_structural_parents,
            "allow_self_attestation": self.allow_self_attestation,
            "metadata": dict(self.metadata),
        }
        if self.direction_id is not None:
            payload["direction_id"] = self.direction_id
        return payload


@dataclass(frozen=True, slots=True)
class ArtifactMetadata:
    """Metadata returned by `POST /api/v1/artifacts`."""

    sha256: str
    media_type: str
    size_bytes: int
    created_at: float

    def to_artifact_ref(self, slot: str) -> ArtifactRef:
        """Bind this uploaded content-addressed blob to a named Direction slot."""
        return ArtifactRef(
            slot=slot,
            sha256=self.sha256,
            media_type=self.media_type,
            size_bytes=self.size_bytes,
        )


@dataclass(frozen=True, slots=True)
class ArtifactHead:
    """Existence and immutable header metadata from `HEAD /api/v1/artifacts/{sha}`."""

    sha256: str
    exists: bool
    media_type: str | None = None
    size_bytes: int | None = None
    etag: str | None = None
    cache_control: str | None = None


@dataclass(frozen=True, slots=True)
class DisputesSummary:
    """Lightweight derived dispute summary embedded in node and lease responses."""

    open_count: int = 0
    contested_tx_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LeaseHandle:
    """Immutable lease credentials and pinned transaction metadata from `CLAIM`."""

    lease_id: str
    claim_token: str
    work_kind: WorkKind
    direction_id: str
    node_id: str
    pinned_tx_id: str
    lease_until: float
    dispute_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkItem:
    """Full work payload returned by `POST /api/v1/leases/claim` (HTTP 200)."""

    lease: LeaseHandle
    node: Mapping[str, JsonValue]
    artifacts: tuple[ArtifactRef, ...] = ()
    disputes: DisputesSummary = field(default_factory=DisputesSummary)
    dispute: Mapping[str, JsonValue] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "node", MappingProxyType(dict(self.node)))
        if self.dispute is not None:
            object.__setattr__(self, "dispute", MappingProxyType(dict(self.dispute)))

    @property
    def lease_id(self) -> str:
        return self.lease.lease_id

    @property
    def claim_token(self) -> str:
        return self.lease.claim_token

    @property
    def work_kind(self) -> WorkKind:
        return self.lease.work_kind

    @property
    def direction_id(self) -> str:
        return self.lease.direction_id

    @property
    def node_id(self) -> str:
        return self.lease.node_id

    @property
    def dispute_id(self) -> str | None:
        return self.lease.dispute_id

    @property
    def pinned_tx_id(self) -> str:
        return self.lease.pinned_tx_id

    @property
    def lease_until(self) -> float:
        return self.lease.lease_until

    def artifact_by_slot(self, slot: str) -> ArtifactRef | None:
        """Return the first artifact reference matching `slot`, if present."""
        for ref in self.artifacts:
            if ref.slot == slot:
                return ref
        return None


@dataclass(frozen=True, slots=True)
class LeaseRenewResult:
    """Response DTO from `POST /api/v1/leases/{lease_id}/renew`."""

    lease_id: str
    lease_until: float
    pinned_tx_id: str


@dataclass(frozen=True, slots=True)
class LeaseSubmitResult:
    """Response DTO from `POST /api/v1/leases/{lease_id}/submit`."""

    gate_outcome: GateSubmitOutcome
    tx_ids: tuple[str, ...]
    effective_stage: NodeStage
    attestation_id: str | None = None
    dispute_status: DisputeStatus | None = None


@dataclass(frozen=True, slots=True)
class LeaseReleaseResult:
    """Response DTO from `POST /api/v1/leases/{lease_id}/release`."""

    lease_id: str
    released: bool
    available_at: float


@dataclass(frozen=True, slots=True)
class ProposalInformationalEdge:
    """Proposal-time non-tainting edge (`REVISES` or `PORTED_FROM`)."""

    target_node_id: str
    relation: InformationalRelation
    target_tx_id: str | None = None

    def __post_init__(self) -> None:
        if self.relation not in (
            InformationalRelation.REVISES,
            InformationalRelation.PORTED_FROM,
        ):
            raise ValueError(
                "ProposalInformationalEdge only permits REVISES or PORTED_FROM "
                f"(got {self.relation!r})"
            )

    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize to `ProposalInformationalEdgeInput` wire shape."""
        out: dict[str, JsonValue] = {
            "target_node_id": self.target_node_id,
            "relation": self.relation.value,
        }
        if self.target_tx_id is not None:
            out["target_tx_id"] = self.target_tx_id
        return out


@dataclass(frozen=True, slots=True)
class AcceptanceInformationalEdge:
    """Acceptance-time non-tainting edge (`SUPPORTS` or `CONTRADICTS`)."""

    target_node_id: str
    relation: InformationalRelation
    target_tx_id: str | None = None

    def __post_init__(self) -> None:
        if self.relation not in (
            InformationalRelation.SUPPORTS,
            InformationalRelation.CONTRADICTS,
        ):
            raise ValueError(
                "AcceptanceInformationalEdge only permits SUPPORTS or CONTRADICTS "
                f"(got {self.relation!r})"
            )

    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize to `AcceptanceInformationalEdgeInput` wire shape."""
        out: dict[str, JsonValue] = {
            "target_node_id": self.target_node_id,
            "relation": self.relation.value,
        }
        if self.target_tx_id is not None:
            out["target_tx_id"] = self.target_tx_id
        return out


@dataclass(frozen=True, slots=True)
class Page[T]:
    """Cursor-paginated list response (`{"items": [...], "next_cursor": ...}`)."""

    items: tuple[T, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class ExternalRefLookupResult:
    """Response DTO from `GET /api/v1/external-refs?uri=...`."""

    canonical_uri: str
    items: tuple[dict[str, JsonValue], ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Response DTO from `GET /api/v1/health`."""

    status: str
    protocol_version: str
    schema_version: str
    test_clock_enabled: bool


# ---------------------------------------------------------------------------
# AvgrsClient (M3-T Contract / M3-I Pure-Stdlib HTTP Implementation)
# ---------------------------------------------------------------------------


class AvgrsClient:
    """Thin pure-stdlib HTTP client for the AVGRS `/api/v1/*` REST API.

    All network calls in M3-I must use Python's stdlib (`http.client`,
    `urllib.request`, `urllib.parse`, `hashlib`, `json`) with zero external
    runtime dependencies. Structured error envelopes are parsed into
    `ApiClientError` (or `StageInvalidatedError` / `LeaseExpiredError`).
    """

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str | None = None,
        timeout_sec: float = 30.0,
        chunk_size: int = 65536,
        user_agent: str = "avgrs-python-client/0.1.0",
    ) -> None:
        if not base_url.strip():
            raise ValueError("base_url must be a non-empty HTTP(S) URL")
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.base_url: str = base_url.rstrip("/")
        self.bearer_token: str | None = bearer_token
        self.timeout_sec: float = timeout_sec
        self.chunk_size: int = chunk_size
        self.user_agent: str = user_agent

    def close(self) -> None:
        """Release any underlying HTTP connection resources."""

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    # ---- System & Dev-Only Test Clock ----

    def health(self) -> HealthStatus:
        """Fetch readiness and protocol version (`GET /api/v1/health`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.health")

    def get_test_clock(self) -> float:
        """Read dev/test server logical clock (`GET /api/v1/_test/clock`).

        Returns the current persisted logical timestamp (`now`) as a `float`.
        Mounted ONLY when the server runs with `--test-clock` (or Rust
        `#[cfg(feature = "test-clock")]`); raises `ApiClientError`
        (`404 NOT_FOUND`) in production. The logical clock is persisted across
        server restarts alongside the test DB (Item 20).
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.get_test_clock")

    def advance_test_clock(self, seconds: float) -> dict[str, JsonValue]:
        """Advance dev/test server clock (`POST /api/v1/_test/clock/advance`).

        Accepts `seconds >= 0`, where `0` is a valid no-op read returning
        `{"now": <float>, "advanced_by": 0.0}`. Persisted across server
        restarts alongside the test DB and returns `404 NOT_FOUND` unless
        `--test-clock` / Rust `#[cfg(feature = "test-clock")]` is enabled
        (Item 20).
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.advance_test_clock")

    # ---- Directions ----

    def create_direction(
        self,
        spec: DirectionSpec | Mapping[str, JsonValue],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Register a Research Direction (`POST /api/v1/directions`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.create_direction")

    def list_directions(
        self,
        *,
        status: DirectionStatus | str | None = None,
        runner_type: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        """List Directions with optional filters (`GET /api/v1/directions`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.list_directions")

    def get_direction(self, direction_id: str) -> dict[str, JsonValue]:
        """Fetch a Direction's full contract (`GET /api/v1/directions/{id}`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_direction")

    def approve_direction(
        self,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Approve a Direction into ACTIVE (`POST /api/v1/directions/{id}/approve`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.approve_direction")

    def deny_direction(
        self,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Deny a Direction (`POST /api/v1/directions/{id}/deny`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.deny_direction")

    def archive_direction(
        self,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Archive an ACTIVE Direction (`POST /api/v1/directions/{id}/archive`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.archive_direction")

    def update_direction_config(
        self,
        direction_id: str,
        updates: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """Prospectively update tunable knobs (`PATCH /api/v1/directions/{id}/config`).

        Attempting to modify immutable semantic/execution fields raises
        `ApiClientError` with `ApiErrorCode.IMMUTABLE_FIELD`.
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.update_direction_config")

    # ---- Content-Addressed Artifacts (Raw Byte Streaming + Local SHA-256) ----

    def upload_artifact(
        self,
        data: bytes | BinaryIO | Iterable[bytes] | Path,
        *,
        media_type: str,
        expected_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> ArtifactMetadata:
        """Stream raw immutable bytes to `POST /api/v1/artifacts`.

        Sends `Content-Type: <media_type>`, optional `X-Expected-Sha256`, and
        optional `Idempotency-Key`. Computes SHA-256 incrementally while
        streaming and raises `ArtifactIntegrityError` if the server-returned
        digest disagrees with the locally computed digest.
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.upload_artifact")

    def head_artifact(self, sha256: str) -> ArtifactHead:
        """Check existence and metadata via `HEAD /api/v1/artifacts/{sha256}`.

        Returns `ArtifactHead(sha256=sha256, exists=False)` on HTTP 404.
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.head_artifact")

    @overload
    def download_artifact(
        self,
        sha256: str,
        *,
        dest: None = None,
        verify_sha256: bool = True,
    ) -> bytes: ...

    @overload
    def download_artifact(
        self,
        sha256: str,
        *,
        dest: BinaryIO | Path,
        verify_sha256: bool = True,
    ) -> int: ...

    def download_artifact(
        self,
        sha256: str,
        *,
        dest: BinaryIO | Path | None = None,
        verify_sha256: bool = True,
    ) -> bytes | int:
        """Stream raw artifact bytes from `GET /api/v1/artifacts/{sha256}`.

        Incrementally hashes received chunks with SHA-256. When `verify_sha256`
        is True (the default), raises `ArtifactIntegrityError` on digest
        mismatch and ensures no corrupted file is left at `dest`.
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.download_artifact")

    # ---- Nodes, Events, Frontier, Graph, Lineage, Subgraph, Edges, Refs ----

    def create_node(
        self,
        direction_id: str,
        *,
        lineage_kind: LineageKind | str,
        parents: Sequence[PinnedParent | Mapping[str, str]] = (),
        payload: Mapping[str, JsonValue],
        input_artifacts: Sequence[ArtifactRef | Mapping[str, JsonValue]] = (),
        informational_edges: Sequence[
            ProposalInformationalEdge | Mapping[str, JsonValue]
        ] = (),
        external_refs: Sequence[str] = (),
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Submit a self-contained PROPOSAL (`POST /api/v1/directions/{id}/nodes`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.create_node")

    def list_nodes(
        self,
        direction_id: str,
        *,
        stage: NodeStage | str | None = None,
        exclude_tainted: bool = False,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        """List projected nodes in a Direction (`GET /api/v1/directions/{id}/nodes`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.list_nodes")

    def get_frontier(
        self,
        direction_id: str,
        *,
        sort_by: str | None = None,
        order: MetricOrder | str | None = None,
        exclude_tainted: bool = True,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        """Query eligible ACCEPTED frontier (`GET /api/v1/directions/{id}/frontier`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_frontier")

    def get_graph(
        self,
        direction_id: str,
        *,
        include_informational: bool = True,
    ) -> dict[str, JsonValue]:
        """Export compact Direction topology (`GET /api/v1/directions/{id}/graph`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_graph")

    def get_node(self, node_id: str) -> dict[str, JsonValue]:
        """Fetch full projected node state (`GET /api/v1/nodes/{node_id}`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_node")

    def get_node_events(self, node_id: str) -> dict[str, JsonValue]:
        """Fetch raw append-only event log (`GET /api/v1/nodes/{node_id}/events`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_node_events")

    def get_lineage(
        self,
        node_id: str,
        *,
        direction: LineageDirection | str = LineageDirection.BOTH,
        depth: int = 3,
        include_informational: bool = False,
    ) -> dict[str, JsonValue]:
        """Query directed lineage neighborhood (`GET /api/v1/nodes/{id}/lineage`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_lineage")

    def query_subgraph(
        self,
        seed_node_ids: Sequence[str],
        *,
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
    ) -> dict[str, JsonValue]:
        """Extract multi-seed subgraph (`POST /api/v1/graph/subgraph`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.query_subgraph")

    def list_edges(
        self,
        *,
        relation: InformationalRelation | str | None = None,
        direction_id: str | None = None,
        source_node_id: str | None = None,
        target_node_id: str | None = None,
        include_inactive: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        """Query filterable informational edges (`GET /api/v1/edges`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.list_edges")

    def lookup_external_ref(
        self,
        uri: str,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        """Lookup cross-Direction nodes citing a URI (`GET /api/v1/external-refs`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.lookup_external_ref")

    # ---- Unified Pull-Based Leases ----

    def claim_lease(
        self,
        *,
        work_kind: WorkKind | str,
        worker_id: str,
        direction_ids: Sequence[str] | None = None,
        runner_types: Sequence[str] | None = None,
        exclude_disputed: bool = False,
        requested_ttl_sec: float | None = None,
        idempotency_key: str | None = None,
    ) -> WorkItem | None:
        """Atomically claim a work lease (`POST /api/v1/leases/claim`).

        Returns `None` when the server responds with `204 No Content`.
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.claim_lease")

    def renew_lease(
        self,
        lease_id: str,
        *,
        claim_token: str,
        extend_sec: float | None = None,
    ) -> LeaseRenewResult:
        """Extend an active lease heartbeat (`POST /api/v1/leases/{id}/renew`).

        Raises `StageInvalidatedError` on `409 STAGE_INVALIDATED` and
        `LeaseExpiredError` on `409 LEASE_EXPIRED`.

        Item 15 (transitive ancestor-taint invalidation): rolling back any
        structural ancestor permanently invalidates all active stage-advancing
        leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on
        transitively `TAINTED` descendants while leaving descendant
        `DISPUTE_REVIEW` leases intact. Even if the ancestor is later restored
        via `Redo`, previously invalidated leases are never resurrected and
        continue to fail with `409 STAGE_INVALIDATED`; callers must abort
        in-flight work and claim a fresh lease.
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.renew_lease")

    def submit_lease(
        self,
        lease_id: str,
        *,
        claim_token: str,
        payload: Mapping[str, JsonValue],
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Submit a gate decision/evidence (`POST /api/v1/leases/{id}/submit`).

        Always sends an `Idempotency-Key` header (auto-generating a UUIDv4 key
        if `idempotency_key` is omitted) and merges `claim_token` into the flat
        submission JSON body.

        Item 18 (idempotency replay precedence): after authentication, the
        server resolves the actor-scoped `Idempotency-Key` *before* lifecycle,
        lease, stage, cooldown, or taint checks, caching ONLY committed `2xx`
        responses (never `4xx`/`5xx`). Replaying an identical request body with
        the same `Idempotency-Key` safely returns the original `2xx` status and
        body with zero re-applied side effects even if the lease later expired
        or the stage advanced, was rolled back, or became `TAINTED`. Reusing
        the same key with a different body raises `ApiClientError`
        (`409 IDEMPOTENCY_CONFLICT`); submitting with a new key on an
        invalidated lease raises `StageInvalidatedError`
        (`409 STAGE_INVALIDATED`).
        """
        raise NotImplementedError("M3-I: implement AvgrsClient.submit_lease")

    def submit_semantic_audit(
        self,
        lease_id: str,
        *,
        claim_token: str,
        verdict: AuditVerdict | str,
        rubric_receipt: Mapping[str, JsonValue],
        reason_code: str | None = None,
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Typed helper submitting a `SemanticAuditSubmission` payload."""
        raise NotImplementedError("M3-I: implement AvgrsClient.submit_semantic_audit")

    def submit_evidence(
        self,
        lease_id: str,
        *,
        claim_token: str,
        evidence_payload: Mapping[str, JsonValue],
        output_artifacts: Sequence[ArtifactRef | Mapping[str, JsonValue]] = (),
        receipt: Mapping[str, JsonValue] | None = None,
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Typed helper submitting an `EvidenceRunSubmission` payload."""
        raise NotImplementedError("M3-I: implement AvgrsClient.submit_evidence")

    def submit_acceptance_review(
        self,
        lease_id: str,
        *,
        claim_token: str,
        verdict: AuditVerdict | str,
        review_receipt: Mapping[str, JsonValue],
        reason_code: str | None = None,
        informational_edges: Sequence[
            AcceptanceInformationalEdge | Mapping[str, JsonValue]
        ] = (),
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Typed helper submitting an `AcceptanceReviewSubmission` payload."""
        raise NotImplementedError(
            "M3-I: implement AvgrsClient.submit_acceptance_review"
        )

    def submit_dispute_review(
        self,
        lease_id: str,
        *,
        claim_token: str,
        verdict: DisputeVerdict | str,
        reason_code: str,
        adjudication_receipt: Mapping[str, JsonValue],
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Typed helper submitting a `DisputeReviewSubmission` payload."""
        raise NotImplementedError("M3-I: implement AvgrsClient.submit_dispute_review")

    def release_lease(
        self,
        lease_id: str,
        *,
        claim_token: str,
        reason: str,
        retry_after_sec: float = 0.0,
    ) -> LeaseReleaseResult:
        """Gracefully surrender a lease (`POST /api/v1/leases/{id}/release`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.release_lease")

    # ---- Disputes ----

    def open_dispute(
        self,
        node_id: str,
        *,
        target_tx_id: str,
        reason_code: str,
        rationale: str,
        evidence_artifacts: Sequence[ArtifactRef | Mapping[str, JsonValue]] = (),
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Open a Direction-scoped dispute (`POST /api/v1/nodes/{id}/disputes`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.open_dispute")

    def list_disputes(
        self,
        *,
        direction_id: str | None = None,
        status: DisputeStatus | str | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        """List disputes with optional filters (`GET /api/v1/disputes`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.list_disputes")

    def get_dispute(self, dispute_id: str) -> dict[str, JsonValue]:
        """Fetch dispute detail and resolution (`GET /api/v1/disputes/{id}`)."""
        raise NotImplementedError("M3-I: implement AvgrsClient.get_dispute")
