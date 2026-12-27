"""Pure-stdlib HTTP REST client contract and frozen DTOs for `/api/v1/*`.

Defines immutable request/response DTOs and the `AvgrsClient` interface
covering every Stage 5.2 endpoint in `avgrs.protocol.schemas.ENDPOINT_SPECS`.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from pathlib import Path
from random import uniform
from tempfile import SpooledTemporaryFile
from types import MappingProxyType, TracebackType
from typing import BinaryIO, Self, overload
from urllib.parse import SplitResult, quote, urlencode, urlsplit
from uuid import uuid4

from avgrs.client.errors import ApiClientError, ArtifactIntegrityError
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
    API_PREFIX,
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
    role_separation_mode: str = "NONE"
    proposer_can_evidence: bool | None = None
    required_acceptance_count: int = 1
    credit_settlement_mode: str = "ON_TERMINAL"
    rejected_unseal_delay_sec: float = 0
    blind_redacted_pointers: tuple[str, ...] = ()
    blind_review_leases: bool = False
    scheduling_policies: Mapping[str, str] = field(default_factory=dict)
    capability_tags: tuple[str, ...] = ()
    require_worker_checkin: bool = False
    dealt_hand_size: int = 3
    dealt_hand_ttl_sec: float = 300
    shortlist_interval_sec: float = 30
    shadow_overlap_rate: float = 0
    max_in_flight_per_sponsor: int = 20
    acceptance_finality_delay_sec: float = 0
    indexed_summary_pointers: tuple[str, ...] = ()
    scope_rubric: str = ""
    deterministic_verifier: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "scheduling_policies",
            MappingProxyType(dict(self.scheduling_policies)),
        )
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
        payload.update(
            scheduling_policies=dict(self.scheduling_policies),
            capability_tags=list(self.capability_tags),
            require_worker_checkin=self.require_worker_checkin,
            dealt_hand_size=self.dealt_hand_size,
            dealt_hand_ttl_sec=self.dealt_hand_ttl_sec,
            shortlist_interval_sec=self.shortlist_interval_sec,
            shadow_overlap_rate=self.shadow_overlap_rate,
            max_in_flight_per_sponsor=self.max_in_flight_per_sponsor,
            acceptance_finality_delay_sec=self.acceptance_finality_delay_sec,
            indexed_summary_pointers=list(self.indexed_summary_pointers),
            scope_rubric=self.scope_rubric,
            role_separation_mode=self.role_separation_mode,
            required_acceptance_count=self.required_acceptance_count,
            credit_settlement_mode=self.credit_settlement_mode,
            rejected_unseal_delay_sec=self.rejected_unseal_delay_sec,
            blind_redacted_pointers=list(self.blind_redacted_pointers),
        )
        if self.proposer_can_evidence is not None:
            payload["proposer_can_evidence"] = self.proposer_can_evidence
        if self.deterministic_verifier is not None:
            payload["deterministic_verifier"] = self.deterministic_verifier
        if self.blind_review_leases:
            payload["blind_review_leases"] = True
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
    distinct_challenger_count: int = 0
    oldest_dispute_age_sec: float | None = None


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
    repin: Mapping[str, JsonValue] | None = None
    scope_rubric: str = ""
    opaque_work_id: str | None = None

    @property
    def payload(self) -> JsonValue:
        return self.node["payload"]

    def __post_init__(self) -> None:
        object.__setattr__(self, "node", MappingProxyType(dict(self.node)))
        if self.dispute is not None:
            object.__setattr__(self, "dispute", MappingProxyType(dict(self.dispute)))
        if self.repin is not None:
            object.__setattr__(self, "repin", MappingProxyType(dict(self.repin)))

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
    submission_ref: str | None = None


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


def _encode(value: object) -> object:
    if isinstance(value, (ProposalInformationalEdge, AcceptanceInformationalEdge)):
        return value.to_dict()
    if isinstance(value, (ArtifactRef, PinnedParent)):
        return asdict(value)
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"Unsupported JSON value {type(value).__name__}")


def _segment(value: str) -> str:
    if value in {"", ".", ".."}:
        raise ValueError("Invalid resource identifier")
    return quote(value, safe="")


_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HEADER_VALUE = re.compile(r"[\t\x20-\x7e\x80-\xff]*")
_PROTECTED_HEADERS = frozenset(
    {
        "accept-encoding",
        "authorization",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "expect",
        "forwarded",
        "host",
        "idempotency-key",
        "keep-alive",
        "range",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "user-agent",
        "x-expected-sha256",
        "x-http-method-override",
        "x-real-ip",
    }
)
_TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})


def _transport_headers(headers: Mapping[str, str]) -> Mapping[str, str]:
    copied: dict[str, str] = {}
    seen: set[str] = set()
    for name, value in headers.items():
        normalized = name.lower()
        if (
            not _HEADER_NAME.fullmatch(name)
            or normalized in _PROTECTED_HEADERS
            or normalized.startswith(("if-", "proxy-", "x-forwarded-"))
            or normalized in seen
        ):
            raise ValueError("Invalid, duplicate, or protected extra header name")
        if not _HEADER_VALUE.fullmatch(value):
            raise ValueError("Invalid extra header value")
        copied[name] = value
        seen.add(normalized)
    return MappingProxyType(copied)


def _https_origin(url: SplitResult) -> tuple[str, int]:
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise ValueError(
            "Extra headers require a configured HTTPS origin without userinfo"
        )
    return url.hostname, 443 if url.port is None else url.port


def _redact_error(value: JsonValue, secrets: re.Pattern[str]) -> JsonValue:
    if isinstance(value, str):
        return secrets.sub("[redacted]", value)
    if isinstance(value, list):
        return [_redact_error(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            secrets.sub("[redacted]", key): _redact_error(item, secrets)
            for key, item in value.items()
        }
    return value


class AvgrsClient:
    """Thin pure-stdlib HTTP client for the AVGRS `/api/v1/*` REST API.

    All network calls in M3-I must use Python's stdlib (`http.client`,
    `urllib.request`, `urllib.parse`, `hashlib`, `json`) with zero external
    runtime dependencies. Structured error envelopes are parsed into
    `ApiClientError` (or `StageInvalidatedError` / `LeaseExpiredError`).

    Optional `extra_headers` carry ingress credentials on the configured
    HTTPS origin. Supply the AVGRS PAT separately as `bearer_token`.
    """

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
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
        self._extra_headers = _transport_headers(extra_headers or {})
        self._extra_headers_origin = (
            _https_origin(urlsplit(self.base_url)) if self._extra_headers else None
        )

    def _response_error(
        self, response: HTTPResponse, bearer_token: str | None
    ) -> ApiClientError:
        if 300 <= response.status < 400:
            return ApiClientError(
                response.status, "UNEXPECTED_REDIRECT", "Unexpected HTTP redirect"
            )
        try:
            envelope: JsonValue = json.load(response)
        except (ValueError, UnicodeError):
            envelope = {}
        request_id = response.getheader("X-Request-Id")
        values = {*self._extra_headers.values(), bearer_token or ""} - {""}
        if values:
            alternatives = sorted(values, key=len, reverse=True)
            secrets = re.compile("|".join(map(re.escape, alternatives)))
            envelope = _redact_error(envelope, secrets)
            if request_id is not None:
                request_id = secrets.sub("[redacted]", request_id)
        return ApiClientError.from_envelope(
            response.status,
            envelope if isinstance(envelope, dict) else {},
            request_id=request_id,
        )

    @contextmanager
    def _request(
        self,
        method: str,
        path: str,
        *,
        data: bytes | Iterable[bytes] | None = None,
        headers: Mapping[str, str] | None = None,
        key: str | None = None,
    ) -> Iterator[HTTPResponse]:
        # Per-request connections avoid proxies, redirects and shared socket
        # state between the runner and its concurrent heartbeat.
        url = urlsplit(self.base_url)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("Expected HTTP(S) base URL")
        if self._extra_headers_origin is not None and (
            url.scheme != "https" or _https_origin(url) != self._extra_headers_origin
        ):
            raise ValueError(
                "Extra headers are restricted to the original HTTPS origin"
            )
        transport = HTTPSConnection if url.scheme == "https" else HTTPConnection
        fields = {
            **self._extra_headers,
            "User-Agent": self.user_agent,
            **(headers or {}),
        }
        bearer_token = self.bearer_token
        if bearer_token is not None:
            fields["Authorization"] = f"Bearer {bearer_token}"
        if key is not None:
            fields["Idempotency-Key"] = key
        # Retry only safe requests with ingress credentials and only before
        # handing the response to a caller that may be consuming its body.
        retries = 2 if self._extra_headers and method in {"GET", "HEAD"} else 0
        for attempt in range(retries + 1):
            with closing(
                transport(url.hostname, url.port, timeout=self.timeout_sec)
            ) as conn:
                if self._extra_headers:
                    conn.set_debuglevel(0)
                try:
                    conn.request(method, url.path + API_PREFIX + path, data, fields)
                    response = conn.getresponse()
                except (ConnectionError, TimeoutError):
                    if attempt == retries:
                        raise
                except HTTPException:
                    if not self._extra_headers:
                        raise
                    # BadStatusLine and similar errors may quote ingress data.
                    raise HTTPException(
                        "Invalid HTTP response from configured origin"
                    ) from None
                else:
                    with response:
                        if 200 <= response.status < 300 or (
                            method == "HEAD" and response.status == 404
                        ):
                            yield response
                            return
                        if (
                            attempt == retries
                            or response.status not in _TRANSIENT_HTTP_STATUSES
                        ):
                            raise self._response_error(response, bearer_token)
            ceiling = 0.25 * 2**attempt
            time.sleep(uniform(ceiling / 2, ceiling))

    def _json(
        self,
        method: str,
        path: str,
        body: object = None,
        key: str | None = None,
        **query: object,
    ) -> dict:
        params = {
            k: str(v).lower() if isinstance(v, bool) else v
            for k, v in query.items()
            if v is not None
        }
        if params:
            path += "?" + urlencode(params)
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, default=_encode, allow_nan=False).encode()
            headers["Content-Type"] = "application/json"
        with self._request(
            method, path, data=data, headers=headers, key=key
        ) as response:
            return {} if response.status == 204 else json.load(response)

    def _page(self, path: str, **query: object) -> Page[dict[str, JsonValue]]:
        result = self._json("GET", path, **query)
        return Page(tuple(result["items"]), result.get("next_cursor"))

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
        return HealthStatus(**self._json("GET", "/health"))

    def get_test_clock(self) -> float:
        """Read dev/test server logical clock (`GET /api/v1/_test/clock`).

        Returns the current persisted logical timestamp (`now`) as a `float`.
        Mounted ONLY when the server runs with `--test-clock` (or Rust
        `#[cfg(feature = "test-clock")]`); raises `ApiClientError`
        (`404 NOT_FOUND`) in production. The logical clock is persisted across
        server restarts alongside the test DB (Item 20).
        """
        return float(self._json("GET", "/_test/clock")["now"])

    def advance_test_clock(self, seconds: float) -> dict[str, JsonValue]:
        """Advance dev/test server clock (`POST /api/v1/_test/clock/advance`).

        Accepts `seconds >= 0`, where `0` is a valid no-op read returning
        `{"now": <float>, "advanced_by": 0.0}`. Persisted across server
        restarts alongside the test DB and returns `404 NOT_FOUND` unless
        `--test-clock` / Rust `#[cfg(feature = "test-clock")]` is enabled
        (Item 20).
        """
        return self._json("POST", "/_test/clock/advance", {"seconds": seconds})

    # ---- Directions ----

    def create_direction(
        self,
        spec: DirectionSpec | Mapping[str, JsonValue],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Register a Research Direction (`POST /api/v1/directions`)."""
        payload = spec.to_create_payload() if isinstance(spec, DirectionSpec) else spec
        return self._json("POST", "/directions", payload, idempotency_key)

    def list_directions(
        self,
        *,
        status: DirectionStatus | str | None = None,
        runner_type: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        """List Directions with optional filters (`GET /api/v1/directions`)."""
        return self._page(
            "/directions",
            status=status,
            runner_type=runner_type,
            cursor=cursor,
            limit=limit,
        )

    def get_direction(self, direction_id: str) -> dict[str, JsonValue]:
        """Fetch a Direction's full contract (`GET /api/v1/directions/{id}`)."""
        return self._json("GET", f"/directions/{_segment(direction_id)}")

    def approve_direction(
        self,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Approve a Direction into ACTIVE (`POST /api/v1/directions/{id}/approve`)."""
        return self._json(
            "POST",
            f"/directions/{_segment(direction_id)}/approve",
            {"reason": reason} if reason is not None else {},
            idempotency_key,
        )

    def deny_direction(
        self,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Deny a Direction (`POST /api/v1/directions/{id}/deny`)."""
        return self._json(
            "POST",
            f"/directions/{_segment(direction_id)}/deny",
            {"reason": reason} if reason is not None else {},
            idempotency_key,
        )

    def archive_direction(
        self,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        """Archive an ACTIVE Direction (`POST /api/v1/directions/{id}/archive`)."""
        return self._json(
            "POST",
            f"/directions/{_segment(direction_id)}/archive",
            {"reason": reason} if reason is not None else {},
            idempotency_key,
        )

    def update_direction_config(
        self,
        direction_id: str,
        updates: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """Prospectively update tunable knobs (`PATCH /api/v1/directions/{id}/config`).

        Attempting to modify immutable semantic/execution fields raises
        `ApiClientError` with `ApiErrorCode.IMMUTABLE_FIELD`.
        """
        return self._json(
            "PATCH", f"/directions/{_segment(direction_id)}/config", updates
        )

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
        digest = hashlib.sha256()

        def chunks() -> Iterator[bytes]:
            if isinstance(data, Path):
                with data.open("rb") as stream:
                    yield from iter(lambda: stream.read(self.chunk_size), b"")
            elif isinstance(data, bytes):
                for offset in range(0, len(data), self.chunk_size):
                    yield data[offset : offset + self.chunk_size]
            elif hasattr(data, "read"):
                yield from iter(lambda: data.read(self.chunk_size), b"")
            else:
                yield from data

        def hashed() -> Iterator[bytes]:
            for chunk in chunks():
                digest.update(chunk)
                yield chunk

        headers = {"Content-Type": media_type}
        if expected_sha256 is not None:
            headers["X-Expected-Sha256"] = expected_sha256
        with self._request(
            "POST", "/artifacts", data=hashed(), headers=headers, key=idempotency_key
        ) as response:
            metadata = ArtifactMetadata(**json.load(response))
        if digest.hexdigest() != metadata.sha256:
            raise ArtifactIntegrityError(
                expected_sha256=digest.hexdigest(), actual_sha256=metadata.sha256
            )
        return metadata

    def head_artifact(self, sha256: str) -> ArtifactHead:
        """Check existence and metadata via `HEAD /api/v1/artifacts/{sha256}`.

        Returns `ArtifactHead(sha256=sha256, exists=False)` on HTTP 404.
        """
        with self._request("HEAD", f"/artifacts/{_segment(sha256)}") as response:
            if response.status == 404:
                return ArtifactHead(sha256, False)
            return ArtifactHead(
                sha256,
                True,
                response.getheader("Content-Type"),
                int(response.headers["Content-Length"]),
                response.getheader("ETag"),
                response.getheader("Cache-Control"),
            )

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
        digest = hashlib.sha256()
        # Stage bytes before publishing to paths or non-seekable destinations.
        with SpooledTemporaryFile(max_size=self.chunk_size) as staged:
            with self._request("GET", f"/artifacts/{_segment(sha256)}") as response:
                while chunk := response.read(self.chunk_size):
                    digest.update(chunk)
                    staged.write(chunk)
            if verify_sha256 and digest.hexdigest() != sha256:
                raise ArtifactIntegrityError(
                    expected_sha256=sha256, actual_sha256=digest.hexdigest()
                )
            count = staged.tell()
            staged.seek(0)
            if dest is None:
                return staged.read()
            if isinstance(dest, Path):
                with dest.open("wb") as stream:
                    shutil.copyfileobj(staged, stream, self.chunk_size)
            else:
                shutil.copyfileobj(staged, dest, self.chunk_size)
            return count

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
        return self._json(
            "POST",
            f"/directions/{_segment(direction_id)}/nodes",
            {
                "lineage_kind": lineage_kind,
                "parents": parents,
                "payload": payload,
                "input_artifacts": input_artifacts,
                "informational_edges": informational_edges,
                "external_refs": external_refs,
            },
            idempotency_key,
        )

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
        return self._page(
            f"/directions/{_segment(direction_id)}/nodes",
            stage=stage,
            exclude_tainted=exclude_tainted,
            exclude_disputed=exclude_disputed,
            cursor=cursor,
            limit=limit,
        )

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
        return self._page(
            f"/directions/{_segment(direction_id)}/frontier",
            sort_by=sort_by,
            order=order,
            exclude_tainted=exclude_tainted,
            exclude_disputed=exclude_disputed,
            cursor=cursor,
            limit=limit,
        )

    def get_graph(
        self,
        direction_id: str,
        *,
        include_informational: bool = True,
    ) -> dict[str, JsonValue]:
        """Export compact Direction topology (`GET /api/v1/directions/{id}/graph`)."""
        return self._json(
            "GET",
            f"/directions/{_segment(direction_id)}/graph",
            include_informational=include_informational,
        )

    def get_node(self, node_id: str) -> dict[str, JsonValue]:
        """Fetch full projected node state (`GET /api/v1/nodes/{node_id}`)."""
        return self._json("GET", f"/nodes/{_segment(node_id)}")

    def get_node_events(self, node_id: str) -> dict[str, JsonValue]:
        """Fetch raw append-only event log (`GET /api/v1/nodes/{node_id}/events`)."""
        return self._json("GET", f"/nodes/{_segment(node_id)}/events")

    def get_lineage(
        self,
        node_id: str,
        *,
        direction: LineageDirection | str = LineageDirection.BOTH,
        depth: int = 3,
        include_informational: bool = False,
    ) -> dict[str, JsonValue]:
        """Query directed lineage neighborhood (`GET /api/v1/nodes/{id}/lineage`)."""
        return self._json(
            "GET",
            f"/nodes/{_segment(node_id)}/lineage",
            direction=direction,
            depth=depth,
            include_informational=include_informational,
        )

    def query_subgraph(
        self,
        seed_node_ids: Sequence[str],
        *,
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
    ) -> dict[str, JsonValue]:
        """Extract multi-seed subgraph (`POST /api/v1/graph/subgraph`)."""
        return self._json(
            "POST",
            "/graph/subgraph",
            {
                "seed_node_ids": seed_node_ids,
                "depth": depth,
                "include_informational": include_informational,
                "include_cross_direction": include_cross_direction,
            },
        )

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
        return self._page(
            "/edges",
            relation=relation,
            direction_id=direction_id,
            source_node_id=source_node_id,
            target_node_id=target_node_id,
            include_inactive=include_inactive,
            cursor=cursor,
            limit=limit,
        )

    def lookup_external_ref(
        self,
        uri: str,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        """Lookup cross-Direction nodes citing a URI (`GET /api/v1/external-refs`)."""
        result = self._json(
            "GET", "/external-refs", uri=uri, cursor=cursor, limit=limit
        )
        return ExternalRefLookupResult(
            result["canonical_uri"], tuple(result["items"]), result.get("next_cursor")
        )

    # ---- Unified Pull-Based Leases ----

    def get_me(self) -> dict[str, JsonValue]:
        return self._json("GET", "/me")

    def get_my_reputation(self) -> dict[str, JsonValue]:
        return self._json("GET", "/me/reputation")

    def list_leases(
        self,
        *,
        direction_id: str | None = None,
        work_kind: WorkKind | str | None = None,
        actor_id: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        return self._page(
            "/leases",
            direction_id=direction_id,
            work_kind=work_kind,
            actor_id=actor_id,
            status=status,
            cursor=cursor,
            limit=limit,
        )

    def list_activity(
        self,
        *,
        direction_id: str | None = None,
        actor_id: str | None = None,
        kinds: Sequence[str] | str | None = None,
        since: float | None = None,
        order: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        if kinds is not None and not isinstance(kinds, str):
            kinds = ",".join(kinds)
        return self._page(
            "/activity",
            direction_id=direction_id,
            actor_id=actor_id,
            kinds=kinds,
            since=since,
            order=order,
            cursor=cursor,
            limit=limit,
        )

    def list_actors(
        self, *, direction_id: str | None = None
    ) -> tuple[dict[str, JsonValue], ...]:
        return self._page("/actors", direction_id=direction_id).items

    def list_external_refs(
        self,
        *,
        direction_id: str | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        return self._page(
            "/external-refs", direction_id=direction_id, q=q, cursor=cursor, limit=limit
        )

    def list_all_repins(
        self,
        *,
        direction_id: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> Page[dict[str, JsonValue]]:
        return self._page(
            "/repins",
            direction_id=direction_id,
            status=status,
            node_id=node_id,
            cursor=cursor,
            limit=limit,
        )

    def checkin_worker(
        self,
        *,
        runner_types: Sequence[str],
        capability_tags: Sequence[str],
        free_slots: int,
        ttl_sec: float = 90,
    ) -> dict[str, JsonValue]:
        return self._json(
            "POST",
            "/workers/checkin",
            {
                "runner_types": list(runner_types),
                "capability_tags": list(capability_tags),
                "free_slots": free_slots,
                "ttl_sec": ttl_sec,
            },
        )

    def get_hand(
        self, direction_id: str, work_kind: WorkKind | str
    ) -> tuple[dict[str, JsonValue], ...]:
        return self._page(
            "/leases/hand", direction_id=direction_id, work_kind=work_kind
        ).items

    def list_open_work(
        self, direction_id: str, work_kind: WorkKind | str
    ) -> tuple[dict[str, JsonValue], ...]:
        return self._page(
            "/leases/open", direction_id=direction_id, work_kind=work_kind
        ).items

    def create_invite(
        self,
        *,
        label: str,
        roles: Sequence[str],
        expires_in_sec: float,
        existing_actor_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        body: dict[str, object] = {
            "label": label,
            "roles": list(roles),
            "expires_in_sec": expires_in_sec,
        }
        if existing_actor_id is not None:
            body["existing_actor_id"] = existing_actor_id
        return self._json("POST", "/admin/invites", body, idempotency_key)

    def accept_invite(
        self, *, invite_code: str, username: str, idempotency_key: str | None = None
    ) -> dict[str, JsonValue]:
        return self._json(
            "POST",
            "/invites/accept",
            {"invite_code": invite_code, "username": username},
            idempotency_key,
        )

    def register_user(
        self, actor_id: str, *, idempotency_key: str | None = None
    ) -> dict[str, JsonValue]:
        return self._json(
            "POST", "/auth/register", {"actor_id": actor_id}, idempotency_key
        )

    def mint_token(
        self,
        label: str,
        *,
        scopes: Sequence[str] | None = None,
        expires_in_sec: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, JsonValue]:
        body: dict[str, object] = {"label": label}
        if scopes is not None:
            body["scopes"] = list(scopes)
        if expires_in_sec is not None:
            body["expires_in_sec"] = expires_in_sec
        return self._json("POST", "/me/tokens", body, idempotency_key)

    def list_tokens(self) -> dict[str, JsonValue]:
        return self._json("GET", "/me/tokens")

    def revoke_token(self, token_id: str) -> None:
        self._json("DELETE", f"/me/tokens/{_segment(token_id)}")

    def admin_get_reputation(self) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/reputation")

    def admin_list_rep_ledger(
        self,
        *,
        sponsor_actor_id: str | None = None,
        kind: str | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> dict[str, JsonValue]:
        return self._json(
            "GET",
            "/admin/reputation/ledger",
            sponsor_actor_id=sponsor_actor_id,
            kind=kind,
            node_id=node_id,
            cursor=cursor,
            limit=limit,
        )

    def admin_list_rep_pairs(self, *, limit: int | None = None) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/reputation/pairs", limit=limit)

    def admin_get_canaries_summary(self) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/canaries/summary")

    def admin_get_scheduler(self) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/scheduler")

    def admin_overview(self) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/overview")

    def admin_list_user_tokens(self, actor_id: str) -> dict[str, JsonValue]:
        return self._json("GET", f"/admin/users/{_segment(actor_id)}/tokens")

    def admin_revoke_user_token(self, actor_id: str, token_id: str) -> None:
        self._json(
            "DELETE", f"/admin/users/{_segment(actor_id)}/tokens/{_segment(token_id)}"
        )

    def admin_revoke_invite(self, invite_id: str) -> None:
        self._json("DELETE", f"/admin/invites/{_segment(invite_id)}")

    def admin_list_users(
        self, *, invited_by: str | None = None
    ) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/users", invited_by=invited_by)

    def admin_disable_user(self, actor_id: str) -> dict[str, JsonValue]:
        return self._json("POST", f"/admin/users/{_segment(actor_id)}/disable")

    def admin_list_invites(
        self, *, created_by: str | None = None
    ) -> dict[str, JsonValue]:
        return self._json("GET", "/admin/invites", created_by=created_by)

    def set_test_reputation(
        self, sponsor_actor_id: str, rep: float, *, created_at: float | None = None
    ) -> dict[str, JsonValue]:
        body: dict[str, object] = {"sponsor_actor_id": sponsor_actor_id, "rep": rep}
        if created_at is not None:
            body["created_at"] = created_at
        return self._json("POST", "/_test/reputation", body)

    def register_test_canary(
        self, direction_id: str, payload: Mapping[str, JsonValue], expected_verdict: str
    ) -> dict[str, JsonValue]:
        return self._json(
            "POST",
            "/_test/canaries",
            {
                "direction_id": direction_id,
                "payload": dict(payload),
                "expected_verdict": expected_verdict,
            },
        )

    def claim_lease(
        self,
        *,
        work_kind: WorkKind | str,
        worker_id: str,
        direction_ids: Sequence[str] | None = None,
        runner_types: Sequence[str] | None = None,
        exclude_disputed: bool = False,
        requested_ttl_sec: float | None = None,
        target_node_id: str | None = None,
        opaque_work_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WorkItem | None:
        """Atomically claim a work lease (`POST /api/v1/leases/claim`).

        Returns `None` when the server responds with `204 No Content`.
        """
        result = self._json(
            "POST",
            "/leases/claim",
            {
                "work_kind": work_kind,
                "worker_id": worker_id,
                "direction_ids": direction_ids,
                "runner_types": runner_types,
                "exclude_disputed": exclude_disputed,
                "requested_ttl_sec": requested_ttl_sec,
                **(
                    {"target_node_id": target_node_id}
                    if target_node_id is not None
                    else {}
                ),
                **(
                    {"opaque_work_id": opaque_work_id}
                    if opaque_work_id is not None
                    else {}
                ),
            },
            idempotency_key,
        )
        if not result:
            return None
        summary = result["disputes"]
        return WorkItem(
            lease=LeaseHandle(
                lease_id=result["lease_id"],
                claim_token=result["claim_token"],
                work_kind=WorkKind(result["work_kind"]),
                direction_id=result["direction_id"],
                node_id=result["node_id"],
                pinned_tx_id=result["pinned_tx_id"],
                lease_until=result["lease_until"],
                dispute_id=result.get("dispute_id"),
            ),
            node=result["node"],
            artifacts=tuple(ArtifactRef(**ref) for ref in result["artifacts"]),
            disputes=DisputesSummary(
                summary["open_count"],
                tuple(summary["contested_tx_ids"]),
                summary.get("distinct_challenger_count", 0),
                summary.get("oldest_dispute_age_sec"),
            ),
            dispute=result.get("dispute"),
            repin=result.get("repin"),
            scope_rubric=result.get("scope_rubric", ""),
            opaque_work_id=result.get("opaque_work_id"),
        )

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
        return LeaseRenewResult(
            **self._json(
                "POST",
                f"/leases/{_segment(lease_id)}/renew",
                {"claim_token": claim_token, "extend_sec": extend_sec},
            )
        )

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
        result = self._json(
            "POST",
            f"/leases/{_segment(lease_id)}/submit",
            {**payload, "claim_token": claim_token},
            idempotency_key if idempotency_key is not None else str(uuid4()),
        )
        status = result.get("dispute_status")
        return LeaseSubmitResult(
            GateSubmitOutcome(result["gate_outcome"]),
            tuple(result["tx_ids"]),
            NodeStage(result["effective_stage"]),
            result.get("attestation_id"),
            DisputeStatus(status) if status else None,
            result.get("submission_ref"),
        )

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
        return self.submit_lease(
            lease_id,
            claim_token=claim_token,
            payload={
                "verdict": verdict,
                "rubric_receipt": rubric_receipt,
                "reason_code": reason_code,
            },
            idempotency_key=idempotency_key,
        )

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
        return self.submit_lease(
            lease_id,
            claim_token=claim_token,
            payload={
                "evidence_payload": evidence_payload,
                "output_artifacts": output_artifacts,
                "receipt": receipt,
            },
            idempotency_key=idempotency_key,
        )

    def submit_acceptance_review(
        self,
        lease_id: str,
        *,
        claim_token: str,
        verdict: AuditVerdict | str,
        review_receipt: Mapping[str, JsonValue],
        rejection_scope: str | None = None,
        fault_attestation_indices: Sequence[int] | None = None,
        reason_code: str | None = None,
        informational_edges: Sequence[
            AcceptanceInformationalEdge | Mapping[str, JsonValue]
        ] = (),
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Typed helper submitting an `AcceptanceReviewSubmission` payload."""
        return self.submit_lease(
            lease_id,
            claim_token=claim_token,
            payload={
                "verdict": verdict,
                "review_receipt": review_receipt,
                **(
                    {"rejection_scope": rejection_scope}
                    if rejection_scope is not None
                    else {}
                ),
                **(
                    {"fault_attestation_indices": fault_attestation_indices}
                    if fault_attestation_indices is not None
                    else {}
                ),
                "reason_code": reason_code,
                "informational_edges": informational_edges,
            },
            idempotency_key=idempotency_key,
        )

    def submit_dispute_review(
        self,
        lease_id: str,
        *,
        claim_token: str,
        verdict: DisputeVerdict | str,
        reason_code: str,
        adjudication_receipt: Mapping[str, JsonValue],
        dismissal_kind: str | None = None,
        idempotency_key: str | None = None,
    ) -> LeaseSubmitResult:
        """Typed helper submitting a `DisputeReviewSubmission` payload."""
        return self.submit_lease(
            lease_id,
            claim_token=claim_token,
            payload={
                "verdict": verdict,
                "reason_code": reason_code,
                "adjudication_receipt": adjudication_receipt,
                **(
                    {"dismissal_kind": dismissal_kind}
                    if dismissal_kind is not None
                    else {}
                ),
            },
            idempotency_key=idempotency_key,
        )

    def release_lease(
        self,
        lease_id: str,
        *,
        claim_token: str,
        reason: str,
        retry_after_sec: float = 0.0,
    ) -> LeaseReleaseResult:
        """Gracefully surrender a lease (`POST /api/v1/leases/{id}/release`)."""
        return LeaseReleaseResult(
            **self._json(
                "POST",
                f"/leases/{_segment(lease_id)}/release",
                {
                    "claim_token": claim_token,
                    "reason": reason,
                    "retry_after_sec": retry_after_sec,
                },
            )
        )

    # ---- Disputes ----

    def request_repin(
        self,
        node_id: str,
        *,
        parent_node_id: str,
        old_parent_tx_id: str,
        new_parent_tx_id: str,
        rationale: str,
        idempotency_key: str | None = None,
    ) -> Mapping[str, JsonValue]:
        """Request review of a replacement acceptance for one structural pin."""
        return MappingProxyType(
            self._json(
                "POST",
                f"/nodes/{_segment(node_id)}/repins",
                {
                    "parent_node_id": parent_node_id,
                    "old_parent_tx_id": old_parent_tx_id,
                    "new_parent_tx_id": new_parent_tx_id,
                    "rationale": rationale,
                },
                idempotency_key,
            )
        )

    def list_repins(self, node_id: str) -> tuple[Mapping[str, JsonValue], ...]:
        """List a node's structural re-pin requests, including resolved requests."""
        result = self._json("GET", f"/nodes/{_segment(node_id)}/repins")
        return tuple(MappingProxyType(item) for item in result["items"])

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
        return self._json(
            "POST",
            f"/nodes/{_segment(node_id)}/disputes",
            {
                "target_tx_id": target_tx_id,
                "reason_code": reason_code,
                "rationale": rationale,
                "evidence_artifacts": evidence_artifacts,
            },
            idempotency_key,
        )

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
        return self._page(
            "/disputes",
            direction_id=direction_id,
            status=status,
            node_id=node_id,
            cursor=cursor,
            limit=limit,
        )

    def get_dispute(self, dispute_id: str) -> dict[str, JsonValue]:
        """Fetch dispute detail and resolution (`GET /api/v1/disputes/{id}`)."""
        return self._json("GET", f"/disputes/{_segment(dispute_id)}")
