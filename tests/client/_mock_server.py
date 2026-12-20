"""Pure-stdlib local HTTP mock server for offline M3-T client integration tests.

Implements the frozen Stage 5.1/5.2 `/api/v1/*` wire contract over
`http.server.ThreadingHTTPServer` bound to `127.0.0.1:0` with scripted fault
injection for error envelopes, SHA-256 corruption, heartbeat invalidation,
idempotency replay/conflict, and anti-self-attestation checks.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import tarfile
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self
from urllib.parse import parse_qs, urlsplit

from avgrs.client import (
    DisputesSummary,
    LeaseHandle,
    WorkItem,
)
from avgrs.core.external_refs import canonicalize_external_ref
from avgrs.core.types import ArtifactRef, JsonValue, LineageKind, NodeStage
from avgrs.protocol.errors import (
    ApiErrorCode,
    http_status_for_error,
    make_error_envelope,
)
from avgrs.protocol.schemas import (
    API_PREFIX,
    ARTIFACT_CACHE_CONTROL,
    DEFAULT_PAGE_LIMIT,
    IMMUTABLE_DIRECTION_FIELDS,
    MUTABLE_DIRECTION_CONFIG_FIELDS,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    DirectionStatus,
    DisputeStatus,
    GateSubmitOutcome,
    MetricAggregation,
    WorkKind,
)

_STAGE_ADVANCING_WORK_KINDS: frozenset[WorkKind] = frozenset(
    {
        WorkKind.SEMANTIC_AUDIT,
        WorkKind.EVIDENCE_RUN,
        WorkKind.ACCEPTANCE_REVIEW,
    }
)


def sha256_hex(data: bytes) -> str:
    """Return lowercase 64-char hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def make_tar_gz_bundle(files: Mapping[str, bytes]) -> bytes:
    """Build an in-memory `.tar.gz` archive containing the given member paths."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 1_700_000_000
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def make_node_detail(
    *,
    node_id: str,
    direction_id: str,
    payload: Mapping[str, JsonValue] | None = None,
    lineage_kind: LineageKind | str = LineageKind.NOVEL,
    parents: Sequence[Mapping[str, str]] = (),
    input_artifacts: Sequence[ArtifactRef | Mapping[str, JsonValue]] = (),
    output_artifacts: Sequence[ArtifactRef | Mapping[str, JsonValue]] = (),
    evidence_attestations: Sequence[Mapping[str, JsonValue]] = (),
    base_stage: NodeStage | str = NodeStage.VERIFIED,
    effective_stage: NodeStage | str | None = None,
    head_tx_id: str = "tx-1",
    tainted: bool = False,
    disputes: Mapping[str, JsonValue] | None = None,
    metrics: Mapping[str, float] | None = None,
    informational_edges: Sequence[Mapping[str, JsonValue]] = (),
    external_refs: Sequence[str] = (),
    created_by: str = "actor-proposer",
    created_at: float = 1_700_000_000.0,
) -> dict[str, JsonValue]:
    """Construct a wire-valid `NodeDetailResponse` dictionary."""
    payload_dict: dict[str, JsonValue] = dict(payload or {"title": f"Node {node_id}"})
    payload_hash = sha256_hex(
        json.dumps(payload_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    lk = lineage_kind.value if isinstance(lineage_kind, LineageKind) else lineage_kind
    bs = base_stage.value if isinstance(base_stage, NodeStage) else base_stage
    es = (
        effective_stage.value
        if isinstance(effective_stage, NodeStage)
        else (effective_stage or bs)
    )
    in_arts = [_artifact_ref_dict(a) for a in input_artifacts]
    out_arts = [_artifact_ref_dict(a) for a in output_artifacts]
    disputes_dict: dict[str, JsonValue] = dict(
        disputes or {"open_count": 0, "contested_tx_ids": []}
    )
    created_event: dict[str, JsonValue] = {
        "kind": "NODE_CREATED",
        "seq": 1,
        "tx_id": head_tx_id,
        "timestamp": created_at,
        "actor_id": created_by,
        "node_id": node_id,
        "direction_id": direction_id,
        "lineage_kind": lk,
        "parents": [dict(p) for p in parents],
        "payload_hash": payload_hash,
        "input_artifacts": in_arts,
        "stage_ttl_sec": 3600.0,
    }
    return {
        "node_id": node_id,
        "direction_id": direction_id,
        "lineage_kind": lk,
        "parents": [dict(p) for p in parents],
        "payload": payload_dict,
        "payload_hash": payload_hash,
        "input_artifacts": in_arts,
        "output_artifacts": out_arts,
        "evidence_attestations": [dict(att) for att in evidence_attestations],
        "base_stage": bs,
        "effective_stage": es,
        "head_tx_id": head_tx_id,
        "active_chain": [created_event],
        "redo_stack": {
            "depth": 0,
            "void_depth": 0,
            "total_voids": 0,
            "last_void_tx_id": None,
            "voided_tx_ids": [],
        },
        "tainted": tainted,
        "taint_report": {"tainted": tainted, "broken_pins": []},
        "disputes": disputes_dict,
        "metrics": dict(metrics or {}),
        "informational_edges": [dict(e) for e in informational_edges],
        "external_refs": list(external_refs),
        "active_lease_count": 0,
        "max_concurrent_leases": 1,
        "stage_deadline": created_at + 3600.0
        if es in ("PROPOSAL", "VERIFIED", "EVIDENCED")
        else None,
        "cooldown_until": None,
        "created_by": created_by,
        "created_at": created_at,
    }


def make_node_summary(detail: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """Project a `NodeDetailResponse` dictionary into `NodeSummary`."""
    return {
        "node_id": detail["node_id"],
        "direction_id": detail["direction_id"],
        "lineage_kind": detail["lineage_kind"],
        "parents": detail["parents"],
        "payload_hash": detail["payload_hash"],
        "base_stage": detail["base_stage"],
        "effective_stage": detail["effective_stage"],
        "head_tx_id": detail["head_tx_id"],
        "tainted": detail["tainted"],
        "disputes": detail["disputes"],
        "active_lease_count": detail["active_lease_count"],
        "max_concurrent_leases": detail["max_concurrent_leases"],
        "stage_deadline": detail["stage_deadline"],
        "cooldown_until": detail["cooldown_until"],
        "metrics": detail["metrics"],
        "created_by": detail["created_by"],
        "created_at": detail["created_at"],
    }


def make_graph_node_summary(detail: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """Project a `NodeDetailResponse` dictionary into `GraphNodeSummary`."""
    return {
        "node_id": detail["node_id"],
        "direction_id": detail["direction_id"],
        "lineage_kind": detail["lineage_kind"],
        "effective_stage": detail["effective_stage"],
        "head_tx_id": detail["head_tx_id"],
        "tainted": detail["tainted"],
        "disputes": detail["disputes"],
        "metrics": detail["metrics"],
        "created_at": detail["created_at"],
    }


def make_work_item(
    *,
    lease_id: str = "lease-1",
    claim_token: str = "claim-tok-1",
    work_kind: WorkKind = WorkKind.EVIDENCE_RUN,
    direction_id: str = "dir-1",
    node_id: str = "node-1",
    pinned_tx_id: str = "tx-2",
    lease_until: float = 1_700_000_900.0,
    node: Mapping[str, JsonValue] | None = None,
    artifacts: Sequence[ArtifactRef] = (),
    disputes: DisputesSummary | None = None,
    dispute_id: str | None = None,
    dispute: Mapping[str, JsonValue] | None = None,
) -> WorkItem:
    """Build a concrete `WorkItem` DTO for direct handler/worker tests."""
    node_dict = (
        dict(node)
        if node is not None
        else make_node_detail(
            node_id=node_id,
            direction_id=direction_id,
            head_tx_id=pinned_tx_id,
            input_artifacts=artifacts,
        )
    )
    return WorkItem(
        lease=LeaseHandle(
            lease_id=lease_id,
            claim_token=claim_token,
            work_kind=work_kind,
            direction_id=direction_id,
            node_id=node_id,
            pinned_tx_id=pinned_tx_id,
            lease_until=lease_until,
            dispute_id=dispute_id,
        ),
        node=node_dict,
        artifacts=tuple(artifacts),
        disputes=disputes or DisputesSummary(),
        dispute=dict(dispute) if dispute is not None else None,
    )


def make_valid_hidden_benchmark_telemetry(
    *,
    benchmark_mode: str = "synthetic",
    status: str = "COMPLETED",
    tier_reached: int = 1,
    primary_score: float | None = 0.84,
    source_entry: str = "src/learner.py",
    source_hashes: Mapping[str, str] | None = None,
) -> dict[str, JsonValue]:
    """Build a provenance-valid telemetry payload for `cl-gpu-docker-v2` tests."""
    tiers: dict[str, JsonValue] = {}
    data_sources = {1: "mnist", 2: "cifar10", 3: "cifar100"}
    for tid in range(1, tier_reached + 1):
        tiers[f"tier{tid}"] = {
            "data_source": (
                "synthetic" if benchmark_mode == "synthetic" else data_sources[tid]
            ),
            "pass_threshold": 0.5,
            "epochs_per_task": 1,
            "primary_score": primary_score if primary_score is not None else 0.0,
        }
    return {
        "benchmark_mode": benchmark_mode,
        "status": status,
        "tier_reached": tier_reached,
        "metrics": {
            "primary_score": primary_score,
            "composite_score": primary_score,
            "wall_clock_sec": 3.5,
            "peak_vram_mb": 256.0,
        },
        "tiers": tiers,
        "abort_reason": None if status == "COMPLETED" else "CANDIDATE_ERROR",
        "provenance": {
            "loader_version": 2,
            "source_entry": source_entry,
            "learner_module": "src.learner",
            "learner_qualname": "DemoLearner",
            "learner_file": source_entry,
            "source_hashes": dict(source_hashes or {}),
        },
    }


def _artifact_ref_dict(
    ref: ArtifactRef | Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    if isinstance(ref, ArtifactRef):
        return {
            "slot": ref.slot,
            "sha256": ref.sha256,
            "media_type": ref.media_type,
            "size_bytes": ref.size_bytes,
        }
    return dict(ref)


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """Captured HTTP request observed by `MockAvgrsServer`."""

    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def json_body(self) -> dict[str, JsonValue]:
        """Decode request body as JSON object."""
        data = json.loads(self.body.decode("utf-8"))
        assert isinstance(data, dict)
        return data


@dataclass(slots=True)
class SeededLeaseJob:
    """A queued work item served by `POST /api/v1/leases/claim`."""

    work_kind: WorkKind
    direction_id: str
    node_id: str
    pinned_tx_id: str
    runner_type: str | None = None
    node: dict[str, JsonValue] = field(default_factory=dict)
    artifacts: list[dict[str, JsonValue]] = field(default_factory=list)
    disputes: dict[str, JsonValue] = field(
        default_factory=lambda: {"open_count": 0, "contested_tx_ids": []}
    )
    dispute_id: str | None = None
    dispute: dict[str, JsonValue] | None = None
    evidence_actor_id: str | None = None
    lease_id: str | None = None
    claim_token: str | None = None
    gate_outcome: GateSubmitOutcome = GateSubmitOutcome.COMMIT
    effective_stage_after_submit: NodeStage = NodeStage.EVIDENCED
    attestation_id: str | None = "att-1"
    dispute_status: DisputeStatus | None = None
    granted_ttl_sec: float | None = None


@dataclass(slots=True)
class _ActiveLease:
    lease_id: str
    claim_token: str
    actor_id: str
    job: SeededLeaseJob
    lease_until: float
    renew_count: int = 0
    released: bool = False
    submitted: bool = False
    invalidated: bool = False
    invalidation_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _ScriptedError:
    status_code: int
    code: ApiErrorCode
    message: str
    details: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class _StoredBlob:
    data: bytes
    media_type: str
    created_at: float


class MockAvgrsServer:
    """Thread-safe local HTTP mock server implementing `/api/v1/*` offline."""

    def __init__(
        self,
        *,
        require_auth: bool = False,
        valid_tokens: Mapping[str, str] | None = None,
        reject_self_attestation: bool = True,
        test_clock_enabled: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._renew_cond = threading.Condition(self._lock)
        self._now: float = 1_700_000_000.0
        self._seq: int = 0

        self.require_auth: bool = require_auth
        self.test_clock_enabled: bool = test_clock_enabled
        self.valid_tokens: dict[str, str] = dict(
            valid_tokens
            or {
                "token-default": "actor-default",
                "token-admin": "actor-admin",
                "token-proposer": "actor-proposer",
                "token-auditor": "actor-auditor",
                "token-evidencer": "actor-evidencer",
                "token-reviewer": "actor-reviewer",
                "token-arbiter": "actor-arbiter",
            }
        )
        self.reject_self_attestation: bool = reject_self_attestation

        self._requests: list[RecordedRequest] = []
        self._scripted_errors: dict[tuple[str, str], deque[_ScriptedError]] = {}
        self._corrupted_downloads: dict[str, bytes] = {}
        self._tampered_upload_sha256: str | None = None
        self._renew_invalidate_after: dict[str, int] = {}
        self._renew_expire_after: dict[str, int] = {}

        # In-memory protocol state
        self.directions: dict[str, dict[str, JsonValue]] = {}
        self.blobs: dict[str, _StoredBlob] = {}
        self.nodes: dict[str, dict[str, JsonValue]] = {}
        self.node_events: dict[str, list[dict[str, JsonValue]]] = {}
        self.edges: list[dict[str, JsonValue]] = []
        self.disputes: dict[str, dict[str, JsonValue]] = {}
        self._lease_queue: list[SeededLeaseJob] = []
        self._active_leases: dict[str, _ActiveLease] = {}
        self.submissions: list[dict[str, JsonValue]] = []
        self.releases: list[dict[str, JsonValue]] = []
        self._idempotency: dict[
            tuple[str, str, str, str], tuple[str, int, bytes, str]
        ] = {}

        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- Lifecycle ----

    def start(self) -> str:
        """Bind to an ephemeral localhost port and start serving in background."""
        server = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch("GET")

            def do_HEAD(self) -> None:  # noqa: N802
                self._dispatch("HEAD")

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

            def do_PATCH(self) -> None:  # noqa: N802
                self._dispatch("PATCH")

            def _read_body(self) -> bytes:
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    chunks: list[bytes] = []
                    while True:
                        line = self.rfile.readline().strip()
                        if not line:
                            break
                        size_hex = line.split(b";", 1)[0]
                        size = int(size_hex, 16)
                        if size == 0:
                            # Drain trailing CRLF / trailer headers
                            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                                pass
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.read(2)  # trailing CRLF
                    return b"".join(chunks)
                raw_len = self.headers.get("Content-Length")
                if raw_len is not None:
                    length = int(raw_len)
                    return self.rfile.read(length) if length > 0 else b""
                return b""

            def _dispatch(self, method: str) -> None:
                body = b"" if method in ("GET", "HEAD") else self._read_body()
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query, keep_blank_values=True)
                headers = {k.lower(): v for k, v in self.headers.items()}
                req = RecordedRequest(
                    method=method,
                    path=parsed.path,
                    query=query,
                    headers=headers,
                    body=body,
                )
                status, resp_headers, resp_body = server._handle_request(req)
                self.send_response(status)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                if status != 204 and "Content-Length" not in resp_headers:
                    self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if method != "HEAD" and status != 204 and resp_body:
                    self.wfile.write(resp_body)

        class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _ReusableThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        """Stop the local HTTP server and join its thread cleanly."""
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        """Return `http://127.0.0.1:<port>` for the running server."""
        if self._httpd is None:
            raise RuntimeError("MockAvgrsServer has not been started")
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    # ---- Test Inspection & Fault Injection Helpers ----

    @property
    def requests(self) -> tuple[RecordedRequest, ...]:
        """Return a snapshot of all recorded HTTP requests."""
        with self._lock:
            return tuple(self._requests)

    def set_now(self, timestamp: float) -> None:
        """Set the mock server's current logical timestamp."""
        with self._lock:
            self._now = float(timestamp)

    def requests_for(
        self,
        method: str,
        path: str,
        *,
        prefix: bool = False,
    ) -> list[RecordedRequest]:
        """Filter recorded requests by HTTP method and exact path or prefix."""
        m = method.upper()
        with self._lock:
            return [
                r
                for r in self._requests
                if r.method == m
                and (r.path.startswith(path) if prefix else r.path == path)
            ]

    def clear_requests(self) -> None:
        """Clear recorded request history."""
        with self._lock:
            self._requests.clear()

    def queue_error(
        self,
        method: str,
        path: str,
        *,
        code: ApiErrorCode,
        message: str = "Injected mock error",
        status_code: int | None = None,
        details: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """Inject a scripted canonical error response for the next matching call."""
        key = (method.upper(), path)
        err = _ScriptedError(
            status_code=(
                status_code if status_code is not None else http_status_for_error(code)
            ),
            code=code,
            message=message,
            details=dict(details or {}),
        )
        with self._lock:
            self._scripted_errors.setdefault(key, deque()).append(err)

    def corrupt_artifact_download(self, sha256: str, corrupted_bytes: bytes) -> None:
        """Serve corrupted bytes when `GET /api/v1/artifacts/{sha256}` is called."""
        with self._lock:
            self._corrupted_downloads[sha256] = corrupted_bytes

    def tamper_next_upload_sha256(self, fake_sha256: str) -> None:
        """Return `fake_sha256` from the next `POST /api/v1/artifacts` response."""
        with self._lock:
            self._tampered_upload_sha256 = fake_sha256

    def renew_invalidate_after(self, lease_id: str, *, after_calls: int = 0) -> None:
        """Return `409 STAGE_INVALIDATED` on renew after `after_calls` successes."""
        with self._lock:
            self._renew_invalidate_after[lease_id] = after_calls

    def renew_expire_after(self, lease_id: str, *, after_calls: int = 0) -> None:
        """Return `409 LEASE_EXPIRED` on renew after `after_calls` successes."""
        with self._lock:
            self._renew_expire_after[lease_id] = after_calls

    def invalidate_lease(
        self,
        lease_id: str,
        *,
        reason: str = "Node stage rolled back while lease was active",
    ) -> bool:
        """Permanently invalidate an active lease (`409 STAGE_INVALIDATED`)."""
        with self._lock:
            lease = self._active_leases.get(lease_id)
            if lease is None:
                return False
            lease.invalidated = True
            lease.invalidation_reason = reason
            return True

    def invalidate_stage_leases_for_nodes(
        self,
        node_ids: Sequence[str],
        *,
        reason: str = "Ancestor rollback transitively tainted descendant node",
    ) -> list[str]:
        """Permanently invalidate stage-advancing leases on `node_ids` (Item 15).

        Invalidates ONLY `SEMANTIC_AUDIT`, `EVIDENCE_RUN`, and
        `ACCEPTANCE_REVIEW` leases while keeping `DISPUTE_REVIEW` leases intact.
        """
        targets = set(node_ids)
        invalidated_ids: list[str] = []
        with self._lock:
            for lease_id, lease in self._active_leases.items():
                if (
                    lease.job.node_id in targets
                    and lease.job.work_kind in _STAGE_ADVANCING_WORK_KINDS
                ):
                    lease.invalidated = True
                    lease.invalidation_reason = reason
                    invalidated_ids.append(lease_id)
        return sorted(invalidated_ids)

    def wait_for_renew(
        self,
        lease_id: str,
        *,
        count: int = 1,
        timeout: float = 3.0,
    ) -> bool:
        """Block until `lease_id` has received at least `count` renew calls."""
        deadline = time.monotonic() + timeout
        with self._renew_cond:
            while True:
                lease = self._active_leases.get(lease_id)
                if lease is not None and lease.renew_count >= count:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._renew_cond.wait(timeout=remaining)

    def renew_count(self, lease_id: str) -> int:
        """Return number of `RENEW` requests handled for `lease_id`."""
        with self._lock:
            lease = self._active_leases.get(lease_id)
            return lease.renew_count if lease is not None else 0

    def seed_blob(
        self,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
    ) -> str:
        """Directly seed an artifact blob into the mock server and return sha256."""
        digest = sha256_hex(data)
        with self._lock:
            self.blobs[digest] = _StoredBlob(
                data=data,
                media_type=media_type,
                created_at=self._now,
            )
        return digest

    def seed_node(self, detail: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """Directly seed a node detail record for graph/frontier/lineage queries."""
        node = dict(detail)
        node_id = str(node["node_id"])
        with self._lock:
            self.nodes[node_id] = node
            chain = node.get("active_chain")
            self.node_events[node_id] = (
                [dict(e) for e in chain if isinstance(e, Mapping)]
                if isinstance(chain, list)
                else []
            )
        return node

    def seed_edge(self, edge: Mapping[str, JsonValue]) -> None:
        """Directly seed an informational edge record for `GET /api/v1/edges`."""
        with self._lock:
            self.edges.append(dict(edge))

    def seed_lease_job(self, job: SeededLeaseJob) -> SeededLeaseJob:
        """Append a claimable work item to the mock lease queue."""
        with self._lock:
            if not job.node:
                job.node = make_node_detail(
                    node_id=job.node_id,
                    direction_id=job.direction_id,
                    head_tx_id=job.pinned_tx_id,
                    input_artifacts=job.artifacts,
                    disputes=job.disputes,
                )
            self._lease_queue.append(job)
        return job

    def seed_active_lease(
        self,
        work_item: WorkItem,
        *,
        actor_id: str = "actor-default",
        evidence_actor_id: str | None = None,
        effective_stage_after_submit: NodeStage = NodeStage.EVIDENCED,
    ) -> None:
        """Register an already-claimed lease (for direct `process_work_item` tests)."""
        job = SeededLeaseJob(
            work_kind=work_item.work_kind,
            direction_id=work_item.direction_id,
            node_id=work_item.node_id,
            pinned_tx_id=work_item.pinned_tx_id,
            node=dict(work_item.node),
            artifacts=[_artifact_ref_dict(a) for a in work_item.artifacts],
            disputes={
                "open_count": work_item.disputes.open_count,
                "contested_tx_ids": list(work_item.disputes.contested_tx_ids),
            },
            dispute_id=work_item.dispute_id,
            dispute=dict(work_item.dispute) if work_item.dispute is not None else None,
            evidence_actor_id=evidence_actor_id,
            lease_id=work_item.lease_id,
            claim_token=work_item.claim_token,
            effective_stage_after_submit=effective_stage_after_submit,
        )
        with self._lock:
            self._active_leases[work_item.lease_id] = _ActiveLease(
                lease_id=work_item.lease_id,
                claim_token=work_item.claim_token,
                actor_id=actor_id,
                job=job,
                lease_until=work_item.lease_until,
            )

    # ---- Internal Request Router ----

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _json_response(
        self,
        status: int,
        payload: Mapping[str, JsonValue],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        return status, headers, body

    def _error_response(
        self,
        code: ApiErrorCode,
        message: str,
        *,
        status_code: int | None = None,
        details: Mapping[str, JsonValue] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        status = status_code if status_code is not None else http_status_for_error(code)
        return self._json_response(
            status, make_error_envelope(code, message, details=details)
        )

    def _resolve_actor(self, req: RecordedRequest) -> tuple[str | None, bool]:
        auth = req.headers.get("authorization")
        if auth is None:
            return (None, False) if self.require_auth else ("actor-default", True)
        if not auth.startswith("Bearer "):
            return None, False
        token = auth[len("Bearer ") :].strip()
        actor = self.valid_tokens.get(token)
        if actor is None:
            return None, False
        return actor, True

    def _handle_request(
        self, req: RecordedRequest
    ) -> tuple[int, dict[str, str], bytes]:
        with self._lock:
            self._requests.append(req)

            # 1. Scripted fault injection
            scripted = self._scripted_errors.get((req.method, req.path))
            if scripted:
                err = scripted.popleft()
                return self._error_response(
                    err.code,
                    err.message,
                    status_code=err.status_code,
                    details=err.details,
                )

            # 2. Health check & dev-only test clock (auth_required=False)
            if req.method == "GET" and req.path == f"{API_PREFIX}/health":
                return self._json_response(
                    200,
                    {
                        "status": "ok",
                        "protocol_version": PROTOCOL_VERSION,
                        "schema_version": SCHEMA_VERSION,
                        "test_clock_enabled": self.test_clock_enabled,
                    },
                )
            if req.method == "GET" and req.path == f"{API_PREFIX}/_test/clock":
                if not self.test_clock_enabled:
                    return self._error_response(
                        ApiErrorCode.NOT_FOUND,
                        "Test clock endpoint is disabled",
                    )
                return self._json_response(200, {"now": self._now})
            if req.method == "POST" and req.path == f"{API_PREFIX}/_test/clock/advance":
                if not self.test_clock_enabled:
                    return self._error_response(
                        ApiErrorCode.NOT_FOUND,
                        "Test clock endpoint is disabled",
                    )
                body = req.json_body()
                raw_sec = body.get("seconds")
                if (
                    isinstance(raw_sec, bool)
                    or not isinstance(raw_sec, (int, float))
                    or not math.isfinite(float(raw_sec))
                    or float(raw_sec) < 0.0
                ):
                    return self._error_response(
                        ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                        "seconds must be a finite number >= 0",
                        details={"field": "seconds"},
                    )
                sec = float(raw_sec)
                self._now += sec
                return self._json_response(200, {"now": self._now, "advanced_by": sec})

            # 3. Bearer auth check
            actor_id, ok = self._resolve_actor(req)
            if not ok or actor_id is None:
                return self._error_response(
                    ApiErrorCode.UNAUTHORIZED,
                    "Missing or invalid Bearer token",
                    details={"scheme": "Bearer"},
                )

            # 4. Route dispatch
            if not req.path.startswith(API_PREFIX):
                return self._error_response(
                    ApiErrorCode.NOT_FOUND, f"Unknown path: {req.path}"
                )
            subpath = req.path[len(API_PREFIX) :]
            return self._route(req, subpath, actor_id)

    def _request_fingerprint(self, req: RecordedRequest) -> str:
        ct = req.headers.get("content-type", "").lower()
        if ct.startswith("application/json") and req.body:
            try:
                parsed = json.loads(req.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return sha256_hex(req.body)
            canonical = json.dumps(
                parsed, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            return sha256_hex(canonical)
        return sha256_hex(req.body)

    def _check_idempotency(
        self,
        req: RecordedRequest,
        actor_id: str,
    ) -> tuple[str | None, tuple[int, dict[str, str], bytes] | None]:
        """Resolve actor-scoped idempotency record BEFORE lifecycle/lease checks."""
        idem_key = req.headers.get("idempotency-key")
        if not idem_key:
            return None, None
        cache_key = (actor_id, req.method, req.path, idem_key)
        body_hash = self._request_fingerprint(req)
        cached = self._idempotency.get(cache_key)
        if cached is not None:
            prev_hash, prev_status, prev_body, prev_ct = cached
            if prev_hash != body_hash:
                return idem_key, self._error_response(
                    ApiErrorCode.IDEMPOTENCY_CONFLICT,
                    "Idempotency-Key reused with different request payload",
                    details={"idempotency_key": idem_key},
                )
            return idem_key, (prev_status, {"Content-Type": prev_ct}, prev_body)
        return idem_key, None

    def _store_idempotency(
        self,
        req: RecordedRequest,
        actor_id: str,
        idem_key: str | None,
        response: tuple[int, dict[str, str], bytes],
    ) -> tuple[int, dict[str, str], bytes]:
        """Cache ONLY committed `2xx` responses (Item 18; never `4xx`/`5xx`)."""
        if idem_key is not None and 200 <= response[0] < 300:
            cache_key = (actor_id, req.method, req.path, idem_key)
            ct = response[1].get("Content-Type", "application/json")
            self._idempotency[cache_key] = (
                self._request_fingerprint(req),
                response[0],
                response[2],
                ct,
            )
        return response

    def _route(
        self,
        req: RecordedRequest,
        subpath: str,
        actor_id: str,
    ) -> tuple[int, dict[str, str], bytes]:
        # Directions
        if subpath == "/directions":
            if req.method == "POST":
                return self._create_direction(req, actor_id)
            if req.method == "GET":
                return self._list_directions(req)

        if subpath.startswith("/directions/"):
            rest = subpath[len("/directions/") :]
            parts = rest.split("/")
            direction_id = parts[0]
            if len(parts) == 1 and req.method == "GET":
                return self._get_direction(direction_id)
            if len(parts) == 2:
                action = parts[1]
                if req.method == "POST" and action in ("approve", "deny", "archive"):
                    return self._direction_action(req, direction_id, action, actor_id)
                if req.method == "PATCH" and action == "config":
                    return self._patch_direction_config(req, direction_id)
                if req.method == "POST" and action == "nodes":
                    return self._create_node(req, direction_id, actor_id)
                if req.method == "GET" and action == "nodes":
                    return self._list_nodes(req, direction_id)
                if req.method == "GET" and action == "frontier":
                    return self._get_frontier(req, direction_id)
                if req.method == "GET" and action == "graph":
                    return self._get_graph(req, direction_id)

        # Artifacts
        if subpath == "/artifacts" and req.method == "POST":
            return self._upload_artifact(req, actor_id)
        if subpath.startswith("/artifacts/"):
            digest = subpath[len("/artifacts/") :]
            if req.method == "HEAD":
                return self._head_artifact(digest)
            if req.method == "GET":
                return self._get_artifact(digest)

        # Nodes & Disputes on nodes
        if subpath.startswith("/nodes/"):
            parts = subpath[len("/nodes/") :].split("/")
            node_id = parts[0]
            if len(parts) == 1 and req.method == "GET":
                return self._get_node(node_id)
            if len(parts) == 2:
                sub = parts[1]
                if req.method == "GET" and sub == "events":
                    return self._get_node_events(node_id)
                if req.method == "GET" and sub == "lineage":
                    return self._get_lineage(req, node_id)
                if req.method == "POST" and sub == "disputes":
                    return self._open_dispute(req, node_id, actor_id)

        # Subgraph / Edges / ExternalRefs
        if subpath == "/graph/subgraph" and req.method == "POST":
            return self._query_subgraph(req)
        if subpath == "/edges" and req.method == "GET":
            return self._list_edges(req)
        if subpath == "/external-refs" and req.method == "GET":
            return self._lookup_external_ref(req)

        # Leases
        if subpath == "/leases/claim" and req.method == "POST":
            return self._claim_lease(req, actor_id)
        if subpath.startswith("/leases/"):
            parts = subpath[len("/leases/") :].split("/")
            if len(parts) == 2 and req.method == "POST":
                lease_id, action = parts
                if action == "renew":
                    return self._renew_lease(req, lease_id)
                if action == "submit":
                    return self._submit_lease(req, lease_id, actor_id)
                if action == "release":
                    return self._release_lease(req, lease_id)

        # Disputes
        if subpath == "/disputes" and req.method == "GET":
            return self._list_disputes(req)
        if subpath.startswith("/disputes/") and req.method == "GET":
            dispute_id = subpath[len("/disputes/") :]
            return self._get_dispute(dispute_id)

        return self._error_response(
            ApiErrorCode.NOT_FOUND, f"Unmatched route: {req.method} {req.path}"
        )

    # ---- Endpoint Handlers ----

    def _create_direction(
        self, req: RecordedRequest, actor_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay
        body = req.json_body()
        criteria = body.get("acceptance_criteria")
        if (
            isinstance(criteria, Mapping)
            and criteria.get("mode", "REVIEWER_LEASE") != "REVIEWER_LEASE"
        ):
            return self._error_response(
                ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                "Only REVIEWER_LEASE acceptance mode is permitted",
            )
        raw_metrics = body.get("indexed_metrics", {})
        if isinstance(raw_metrics, Mapping):
            valid_aggs = {a.value for a in MetricAggregation}
            for metric_name, spec in raw_metrics.items():
                if isinstance(spec, Mapping) and "aggregation" in spec:
                    agg_val = spec["aggregation"]
                    if not isinstance(agg_val, str) or agg_val not in valid_aggs:
                        return self._error_response(
                            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                            f"Invalid aggregation {agg_val!r} for metric "
                            f"{metric_name!r}",
                            details={"metric": str(metric_name)},
                        )
        direction_id = str(body.get("direction_id") or self._next_id("dir"))
        record: dict[str, JsonValue] = {
            "direction_id": direction_id,
            "status": DirectionStatus.PENDING_APPROVAL.value,
            "title": body["title"],
            "description": body.get("description", ""),
            "created_by": actor_id,
            "created_at": self._now,
            "updated_at": self._now,
            "supersedes_direction_id": body.get("supersedes_direction_id"),
            "hypothesis_schema": body["hypothesis_schema"],
            "verification_rubric": body["verification_rubric"],
            "execution_profile": body["execution_profile"],
            "acceptance_criteria": body["acceptance_criteria"],
            "indexed_metrics": body.get("indexed_metrics", {}),
            "stage_ttls": body["stage_ttls"],
            "appeal_cooldown_sec": body.get("appeal_cooldown_sec", 0.0),
            "dispute_ttl": body.get("dispute_ttl", 86400.0),
            "max_void_depth": body.get("max_void_depth", 3),
            "max_voids_per_node": body.get("max_voids_per_node", 10),
            "max_concurrent_leases": body.get("max_concurrent_leases", 1),
            "max_lease_ttl": body.get("max_lease_ttl", 900.0),
            "required_evidence_count": body.get("required_evidence_count", 1),
            "max_structural_parents": body.get("max_structural_parents", 2),
            "allow_self_attestation": body.get("allow_self_attestation", False),
            "metadata": body.get("metadata", {}),
        }
        self.directions[direction_id] = record
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(201, record)
        )

    def _list_directions(
        self, req: RecordedRequest
    ) -> tuple[int, dict[str, str], bytes]:
        status_filter = _q_first(req.query, "status")
        runner_filter = _q_first(req.query, "runner_type")
        items = list(self.directions.values())
        if status_filter is not None:
            items = [d for d in items if d["status"] == status_filter]
        if runner_filter is not None:
            items = [
                d
                for d in items
                if isinstance(d["execution_profile"], Mapping)
                and d["execution_profile"].get("runner_type") == runner_filter
            ]
        page, next_cursor = _paginate(items, req.query)
        return self._json_response(200, {"items": page, "next_cursor": next_cursor})

    def _get_direction(self, direction_id: str) -> tuple[int, dict[str, str], bytes]:
        record = self.directions.get(direction_id)
        if record is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Direction {direction_id!r} not found"
            )
        return self._json_response(200, record)

    def _direction_action(
        self,
        req: RecordedRequest,
        direction_id: str,
        action: str,
        actor_id: str,
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay
        record = self.directions.get(direction_id)
        if record is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Direction {direction_id!r} not found"
            )
        status_map = {
            "approve": DirectionStatus.ACTIVE.value,
            "deny": DirectionStatus.DENIED.value,
            "archive": DirectionStatus.ARCHIVED.value,
        }
        record["status"] = status_map[action]
        record["updated_at"] = self._now
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(200, record)
        )

    def _patch_direction_config(
        self, req: RecordedRequest, direction_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        record = self.directions.get(direction_id)
        if record is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Direction {direction_id!r} not found"
            )
        updates = req.json_body()
        for key in updates:
            if key in IMMUTABLE_DIRECTION_FIELDS:
                return self._error_response(
                    ApiErrorCode.IMMUTABLE_FIELD,
                    f"Field {key!r} is immutable once registered",
                    details={"field": key},
                )
            if key not in MUTABLE_DIRECTION_CONFIG_FIELDS:
                return self._error_response(
                    ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                    f"Unknown config field {key!r}",
                    details={"field": key},
                )
        record.update(updates)
        record["updated_at"] = self._now
        return self._json_response(200, record)

    def _upload_artifact(
        self, req: RecordedRequest, actor_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay
        media_type = req.headers.get("content-type", "application/octet-stream")
        actual_sha = sha256_hex(req.body)
        expected_sha = req.headers.get("x-expected-sha256")
        if expected_sha is not None and expected_sha.lower() != actual_sha:
            return self._error_response(
                ApiErrorCode.ARTIFACT_HASH_MISMATCH,
                "Uploaded artifact SHA-256 does not match X-Expected-Sha256",
                details={"expected": expected_sha, "actual": actual_sha},
            )
        existed = actual_sha in self.blobs
        if not existed:
            self.blobs[actual_sha] = _StoredBlob(
                data=req.body,
                media_type=media_type,
                created_at=self._now,
            )
        blob = self.blobs[actual_sha]
        returned_sha = actual_sha
        if self._tampered_upload_sha256 is not None:
            returned_sha = self._tampered_upload_sha256
            self._tampered_upload_sha256 = None
        payload: dict[str, JsonValue] = {
            "sha256": returned_sha,
            "media_type": blob.media_type,
            "size_bytes": len(blob.data),
            "created_at": blob.created_at,
        }
        status = 200 if existed else 201
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(status, payload)
        )

    def _head_artifact(self, sha256: str) -> tuple[int, dict[str, str], bytes]:
        blob = self.blobs.get(sha256)
        if blob is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Artifact {sha256} not found"
            )
        headers = {
            "Content-Type": blob.media_type,
            "Content-Length": str(len(blob.data)),
            "ETag": f'"{sha256}"',
            "Cache-Control": ARTIFACT_CACHE_CONTROL,
        }
        return 200, headers, b""

    def _get_artifact(self, sha256: str) -> tuple[int, dict[str, str], bytes]:
        blob = self.blobs.get(sha256)
        if blob is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Artifact {sha256} not found"
            )
        body = self._corrupted_downloads.get(sha256, blob.data)
        headers = {
            "Content-Type": blob.media_type,
            "Content-Length": str(len(body)),
            "ETag": f'"{sha256}"',
            "Cache-Control": ARTIFACT_CACHE_CONTROL,
        }
        return 200, headers, body

    def _create_node(
        self, req: RecordedRequest, direction_id: str, actor_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay
        body = req.json_body()
        node_id = self._next_id("node")
        tx_id = self._next_id("tx")
        ext_refs = [
            canonicalize_external_ref(str(u))
            for u in _as_list(body.get("external_refs"))
        ]
        info_edges: list[dict[str, JsonValue]] = []
        for raw_edge in _as_list(body.get("informational_edges")):
            if isinstance(raw_edge, Mapping):
                rec: dict[str, JsonValue] = {
                    "edge_id": self._next_id("edge"),
                    "source_node_id": node_id,
                    "source_direction_id": direction_id,
                    "target_node_id": str(raw_edge["target_node_id"]),
                    "target_direction_id": direction_id,
                    "relation": str(raw_edge["relation"]),
                    "source_tx_id": tx_id,
                    "target_tx_id": raw_edge.get("target_tx_id"),
                    "active": True,
                }
                info_edges.append(rec)
                self.edges.append(rec)
        detail = make_node_detail(
            node_id=node_id,
            direction_id=direction_id,
            payload=body["payload"],  # type: ignore[arg-type]
            lineage_kind=str(body["lineage_kind"]),
            parents=_as_list(body.get("parents")),  # type: ignore[arg-type]
            input_artifacts=_as_list(body.get("input_artifacts")),  # type: ignore[arg-type]
            base_stage=NodeStage.PROPOSAL,
            effective_stage=NodeStage.PROPOSAL,
            head_tx_id=tx_id,
            informational_edges=info_edges,
            external_refs=ext_refs,
            created_by=actor_id,
            created_at=self._now,
        )
        self.seed_node(detail)
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(201, detail)
        )

    def _list_nodes(
        self, req: RecordedRequest, direction_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        stage = _q_first(req.query, "stage")
        exclude_tainted = _q_bool(req.query, "exclude_tainted", default=False)
        exclude_disputed = _q_bool(req.query, "exclude_disputed", default=False)
        items = [
            make_node_summary(n)
            for n in self.nodes.values()
            if n["direction_id"] == direction_id
            and (stage is None or n["effective_stage"] == stage)
            and (not exclude_tainted or not bool(n["tainted"]))
            and (not exclude_disputed or _open_dispute_count(n) == 0)
        ]
        page, next_cursor = _paginate(items, req.query)
        return self._json_response(200, {"items": page, "next_cursor": next_cursor})

    def _get_frontier(
        self, req: RecordedRequest, direction_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        sort_by = _q_first(req.query, "sort_by")
        order = _q_first(req.query, "order") or "desc"
        exclude_tainted = _q_bool(req.query, "exclude_tainted", default=True)
        exclude_disputed = _q_bool(req.query, "exclude_disputed", default=False)
        items = [
            make_node_summary(n)
            for n in self.nodes.values()
            if n["direction_id"] == direction_id
            and n["effective_stage"] == NodeStage.ACCEPTED.value
            and (not exclude_tainted or not bool(n["tainted"]))
            and (not exclude_disputed or _open_dispute_count(n) == 0)
        ]
        if sort_by is not None:
            reverse = order.lower() != "asc"
            items.sort(
                key=lambda n: float(
                    n["metrics"].get(sort_by, float("-inf"))  # type: ignore[union-attr, arg-type]
                ),
                reverse=reverse,
            )
        page, next_cursor = _paginate(items, req.query)
        return self._json_response(200, {"items": page, "next_cursor": next_cursor})

    def _get_graph(
        self, req: RecordedRequest, direction_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        include_info = _q_bool(req.query, "include_informational", default=True)
        dir_nodes = [
            n for n in self.nodes.values() if n["direction_id"] == direction_id
        ]
        struct_edges: list[dict[str, JsonValue]] = []
        for n in dir_nodes:
            for p in _as_list(n.get("parents")):
                if isinstance(p, Mapping):
                    struct_edges.append(
                        {
                            "parent_node_id": str(p["parent_node_id"]),
                            "parent_tx_id": str(p["parent_tx_id"]),
                            "child_node_id": str(n["node_id"]),
                            "direction_id": direction_id,
                            "lineage_kind": str(n["lineage_kind"]),
                            "pin_valid": not bool(n["tainted"]),
                        }
                    )
        info_edges = (
            [
                e
                for e in self.edges
                if e["source_direction_id"] == direction_id
                or e["target_direction_id"] == direction_id
            ]
            if include_info
            else []
        )
        return self._json_response(
            200,
            {
                "direction_id": direction_id,
                "generated_at": self._now,
                "nodes": [make_graph_node_summary(n) for n in dir_nodes],
                "structural_edges": struct_edges,
                "informational_edges": info_edges,
            },
        )

    def _get_node(self, node_id: str) -> tuple[int, dict[str, str], bytes]:
        node = self.nodes.get(node_id)
        if node is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Node {node_id!r} not found"
            )
        return self._json_response(200, node)

    def _get_node_events(self, node_id: str) -> tuple[int, dict[str, str], bytes]:
        node = self.nodes.get(node_id)
        if node is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Node {node_id!r} not found"
            )
        return self._json_response(
            200,
            {
                "node_id": node_id,
                "direction_id": node["direction_id"],
                "events": self.node_events.get(node_id, []),
            },
        )

    def _get_lineage(
        self, req: RecordedRequest, node_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        seed = self.nodes.get(node_id)
        if seed is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Node {node_id!r} not found"
            )
        include_info = _q_bool(req.query, "include_informational", default=False)
        selected_ids = {node_id}
        struct_edges: list[dict[str, JsonValue]] = []
        for n in self.nodes.values():
            for p in _as_list(n.get("parents")):
                if isinstance(p, Mapping):
                    pid = str(p["parent_node_id"])
                    cid = str(n["node_id"])
                    if pid == node_id or cid == node_id:
                        selected_ids.add(pid)
                        selected_ids.add(cid)
                        struct_edges.append(
                            {
                                "parent_node_id": pid,
                                "parent_tx_id": str(p["parent_tx_id"]),
                                "child_node_id": cid,
                                "direction_id": str(n["direction_id"]),
                                "lineage_kind": str(n["lineage_kind"]),
                                "pin_valid": not bool(n["tainted"]),
                            }
                        )
        info_edges = (
            [
                e
                for e in self.edges
                if e["source_node_id"] in selected_ids
                or e["target_node_id"] in selected_ids
            ]
            if include_info
            else []
        )
        return self._json_response(
            200,
            {
                "seed_node_ids": [node_id],
                "nodes": [
                    make_graph_node_summary(self.nodes[nid])
                    for nid in sorted(selected_ids)
                    if nid in self.nodes
                ],
                "structural_edges": struct_edges,
                "informational_edges": info_edges,
            },
        )

    def _query_subgraph(
        self, req: RecordedRequest
    ) -> tuple[int, dict[str, str], bytes]:
        body = req.json_body()
        seeds = [str(s) for s in _as_list(body.get("seed_node_ids"))]
        include_info = bool(body.get("include_informational", True))
        selected_ids = set(seeds)
        struct_edges: list[dict[str, JsonValue]] = []
        for n in self.nodes.values():
            for p in _as_list(n.get("parents")):
                if isinstance(p, Mapping):
                    pid = str(p["parent_node_id"])
                    cid = str(n["node_id"])
                    if pid in selected_ids or cid in selected_ids:
                        selected_ids.add(pid)
                        selected_ids.add(cid)
                        struct_edges.append(
                            {
                                "parent_node_id": pid,
                                "parent_tx_id": str(p["parent_tx_id"]),
                                "child_node_id": cid,
                                "direction_id": str(n["direction_id"]),
                                "lineage_kind": str(n["lineage_kind"]),
                                "pin_valid": not bool(n["tainted"]),
                            }
                        )
        info_edges = (
            [
                e
                for e in self.edges
                if e["source_node_id"] in selected_ids
                or e["target_node_id"] in selected_ids
            ]
            if include_info
            else []
        )
        return self._json_response(
            200,
            {
                "seed_node_ids": seeds,
                "nodes": [
                    make_graph_node_summary(self.nodes[nid])
                    for nid in sorted(selected_ids)
                    if nid in self.nodes
                ],
                "structural_edges": struct_edges,
                "informational_edges": info_edges,
            },
        )

    def _list_edges(self, req: RecordedRequest) -> tuple[int, dict[str, str], bytes]:
        relation = _q_first(req.query, "relation")
        direction_id = _q_first(req.query, "direction_id")
        source_node_id = _q_first(req.query, "source_node_id")
        target_node_id = _q_first(req.query, "target_node_id")
        include_inactive = _q_bool(req.query, "include_inactive", default=False)
        items = [
            e
            for e in self.edges
            if (relation is None or e["relation"] == relation)
            and (
                direction_id is None
                or e["source_direction_id"] == direction_id
                or e["target_direction_id"] == direction_id
            )
            and (source_node_id is None or e["source_node_id"] == source_node_id)
            and (target_node_id is None or e["target_node_id"] == target_node_id)
            and (include_inactive or bool(e["active"]))
        ]
        page, next_cursor = _paginate(items, req.query)
        return self._json_response(200, {"items": page, "next_cursor": next_cursor})

    def _lookup_external_ref(
        self, req: RecordedRequest
    ) -> tuple[int, dict[str, str], bytes]:
        raw_uri = _q_first(req.query, "uri")
        if not raw_uri:
            return self._error_response(
                ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                "Missing required query param uri",
            )
        canonical = canonicalize_external_ref(raw_uri)
        hits: list[dict[str, JsonValue]] = []
        for n in self.nodes.values():
            refs = _as_list(n.get("external_refs"))
            if canonical in refs:
                hits.append(
                    {
                        "node_id": n["node_id"],
                        "direction_id": n["direction_id"],
                        "effective_stage": n["effective_stage"],
                        "tainted": n["tainted"],
                        "created_at": n["created_at"],
                    }
                )
        page, next_cursor = _paginate(hits, req.query)
        return self._json_response(
            200,
            {
                "canonical_uri": canonical,
                "items": page,
                "next_cursor": next_cursor,
            },
        )

    def _claim_lease(
        self, req: RecordedRequest, actor_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay
        body = req.json_body()
        work_kind = str(body["work_kind"])
        direction_ids = body.get("direction_ids")
        runner_types = body.get("runner_types")
        exclude_disputed = bool(body.get("exclude_disputed", False))
        requested_ttl = float(body.get("requested_ttl_sec") or 300.0)  # type: ignore[arg-type]

        match_idx: int | None = None
        for idx, job in enumerate(self._lease_queue):
            if job.work_kind.value != work_kind:
                continue
            if (
                isinstance(direction_ids, list)
                and job.direction_id not in direction_ids
            ):
                continue
            if isinstance(runner_types, list) and job.runner_type not in runner_types:
                continue
            open_cnt = int(job.disputes.get("open_count", 0))  # type: ignore[arg-type]
            if exclude_disputed and open_cnt > 0:
                continue
            match_idx = idx
            break

        if match_idx is None:
            return 204, {}, b""

        job = self._lease_queue.pop(match_idx)
        lease_id = job.lease_id or self._next_id("lease")
        claim_token = job.claim_token or self._next_id("claim-tok")
        effective_ttl = (
            min(requested_ttl, job.granted_ttl_sec)
            if job.granted_ttl_sec is not None
            else requested_ttl
        )
        lease_until = self._now + effective_ttl
        self._active_leases[lease_id] = _ActiveLease(
            lease_id=lease_id,
            claim_token=claim_token,
            actor_id=actor_id,
            job=job,
            lease_until=lease_until,
        )
        resp_payload: dict[str, JsonValue] = {
            "lease_id": lease_id,
            "claim_token": claim_token,
            "work_kind": job.work_kind.value,
            "direction_id": job.direction_id,
            "node_id": job.node_id,
            "dispute_id": job.dispute_id,
            "pinned_tx_id": job.pinned_tx_id,
            "lease_until": lease_until,
            "node": job.node,
            "artifacts": job.artifacts,
            "disputes": job.disputes,
            "dispute": job.dispute,
        }
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(200, resp_payload)
        )

    def _renew_lease(
        self, req: RecordedRequest, lease_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        lease = self._active_leases.get(lease_id)
        if lease is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Lease {lease_id!r} not found"
            )
        body = req.json_body()
        if body.get("claim_token") != lease.claim_token:
            return self._error_response(
                ApiErrorCode.INVALID_CLAIM_TOKEN, "Claim token mismatch"
            )

        if lease.invalidated:
            lease.renew_count += 1
            self._renew_cond.notify_all()
            return self._error_response(
                ApiErrorCode.STAGE_INVALIDATED,
                lease.invalidation_reason
                or "Node stage rolled back while lease was active",
                details={
                    "lease_id": lease_id,
                    "pinned_tx_id": lease.job.pinned_tx_id,
                },
            )

        invalidate_after = self._renew_invalidate_after.get(lease_id)
        if invalidate_after is not None and lease.renew_count >= invalidate_after:
            lease.invalidated = True
            lease.renew_count += 1
            self._renew_cond.notify_all()
            return self._error_response(
                ApiErrorCode.STAGE_INVALIDATED,
                "Node stage rolled back while lease was active",
                details={
                    "lease_id": lease_id,
                    "pinned_tx_id": lease.job.pinned_tx_id,
                },
            )

        expire_after = self._renew_expire_after.get(lease_id)
        if (
            expire_after is not None and lease.renew_count >= expire_after
        ) or lease.lease_until <= self._now:
            lease.renew_count += 1
            self._renew_cond.notify_all()
            return self._error_response(
                ApiErrorCode.LEASE_EXPIRED,
                "Lease deadline has expired",
                details={"lease_id": lease_id},
            )

        extend_sec = float(body.get("extend_sec") or 300.0)  # type: ignore[arg-type]
        lease.lease_until = self._now + extend_sec
        lease.renew_count += 1
        self._renew_cond.notify_all()
        return self._json_response(
            200,
            {
                "lease_id": lease_id,
                "lease_until": lease.lease_until,
                "pinned_tx_id": lease.job.pinned_tx_id,
            },
        )

    def _submit_lease(
        self, req: RecordedRequest, lease_id: str, actor_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key = req.headers.get("idempotency-key")
        if not idem_key:
            return self._error_response(
                ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                "Idempotency-Key header is required on lease submit",
            )
        _, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay

        lease = self._active_leases.get(lease_id)
        if lease is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Lease {lease_id!r} not found"
            )
        body = req.json_body()
        if body.get("claim_token") != lease.claim_token:
            return self._error_response(
                ApiErrorCode.INVALID_CLAIM_TOKEN, "Claim token mismatch"
            )
        if lease.invalidated:
            return self._error_response(
                ApiErrorCode.STAGE_INVALIDATED,
                lease.invalidation_reason
                or "Node stage rolled back while lease was active",
                details={
                    "lease_id": lease_id,
                    "pinned_tx_id": lease.job.pinned_tx_id,
                },
            )
        if lease.lease_until <= self._now:
            return self._error_response(
                ApiErrorCode.LEASE_EXPIRED,
                "Lease deadline has expired",
                details={"lease_id": lease_id},
            )

        if (
            self.reject_self_attestation
            and lease.job.work_kind is WorkKind.ACCEPTANCE_REVIEW
            and lease.job.evidence_actor_id is not None
            and actor_id == lease.job.evidence_actor_id
        ):
            return self._error_response(
                ApiErrorCode.SELF_ATTESTATION_FORBIDDEN,
                "Acceptance reviewer actor_id must differ from evidence actor_id",
                details={
                    "actor_id": actor_id,
                    "evidence_actor_id": lease.job.evidence_actor_id,
                },
            )

        lease.submitted = True
        self.submissions.append(
            {
                "lease_id": lease_id,
                "node_id": lease.job.node_id,
                "actor_id": actor_id,
                "idempotency_key": idem_key,
                "body": body,
            }
        )
        tx_id = self._next_id("tx")
        stage = lease.job.effective_stage_after_submit.value
        if lease.job.work_kind is WorkKind.ACCEPTANCE_REVIEW:
            verdict = body.get("verdict")
            if verdict == "PASS":
                stage = NodeStage.ACCEPTED.value
            elif verdict == "FAIL":
                stage = NodeStage.REJECTED.value
        resp_payload: dict[str, JsonValue] = {
            "gate_outcome": lease.job.gate_outcome.value,
            "tx_ids": [tx_id]
            if lease.job.gate_outcome is GateSubmitOutcome.COMMIT
            else [],
            "effective_stage": stage,
            "attestation_id": lease.job.attestation_id,
            "dispute_status": (
                lease.job.dispute_status.value
                if lease.job.dispute_status is not None
                else None
            ),
        }
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(200, resp_payload)
        )

    def _release_lease(
        self, req: RecordedRequest, lease_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        lease = self._active_leases.get(lease_id)
        if lease is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Lease {lease_id!r} not found"
            )
        body = req.json_body()
        if body.get("claim_token") != lease.claim_token:
            return self._error_response(
                ApiErrorCode.INVALID_CLAIM_TOKEN, "Claim token mismatch"
            )
        if lease.invalidated:
            return self._error_response(
                ApiErrorCode.STAGE_INVALIDATED,
                lease.invalidation_reason
                or "Node stage rolled back while lease was active",
                details={
                    "lease_id": lease_id,
                    "pinned_tx_id": lease.job.pinned_tx_id,
                },
            )
        if lease.lease_until <= self._now:
            return self._error_response(
                ApiErrorCode.LEASE_EXPIRED,
                "Lease deadline has expired",
                details={"lease_id": lease_id},
            )
        retry_after = float(body.get("retry_after_sec") or 0.0)  # type: ignore[arg-type]
        reason = str(body["reason"])
        lease.released = True
        available_at = self._now + retry_after
        self.releases.append(
            {
                "lease_id": lease_id,
                "node_id": lease.job.node_id,
                "reason": reason,
                "retry_after_sec": retry_after,
                "available_at": available_at,
            }
        )
        return self._json_response(
            200,
            {
                "lease_id": lease_id,
                "released": True,
                "available_at": available_at,
            },
        )

    def _open_dispute(
        self, req: RecordedRequest, node_id: str, actor_id: str
    ) -> tuple[int, dict[str, str], bytes]:
        idem_key, replay = self._check_idempotency(req, actor_id)
        if replay is not None:
            return replay
        node = self.nodes.get(node_id)
        if node is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Node {node_id!r} not found"
            )
        body = req.json_body()
        dispute_id = self._next_id("disp")
        record: dict[str, JsonValue] = {
            "dispute_id": dispute_id,
            "direction_id": node["direction_id"],
            "node_id": node_id,
            "target_tx_id": body["target_tx_id"],
            "status": DisputeStatus.OPEN.value,
            "reason_code": body["reason_code"],
            "rationale": body["rationale"],
            "evidence_artifacts": _as_list(body.get("evidence_artifacts")),
            "opened_by": actor_id,
            "opened_at": self._now,
            "expires_at": self._now + 86400.0,
            "resolved_by": None,
            "resolved_at": None,
            "resolution_tx_ids": [],
            "resolution_reason_code": None,
        }
        self.disputes[dispute_id] = record
        return self._store_idempotency(
            req, actor_id, idem_key, self._json_response(201, record)
        )

    def _list_disputes(self, req: RecordedRequest) -> tuple[int, dict[str, str], bytes]:
        direction_id = _q_first(req.query, "direction_id")
        status = _q_first(req.query, "status")
        node_id = _q_first(req.query, "node_id")
        items = [
            d
            for d in self.disputes.values()
            if (direction_id is None or d["direction_id"] == direction_id)
            and (status is None or d["status"] == status)
            and (node_id is None or d["node_id"] == node_id)
        ]
        page, next_cursor = _paginate(items, req.query)
        return self._json_response(200, {"items": page, "next_cursor": next_cursor})

    def _get_dispute(self, dispute_id: str) -> tuple[int, dict[str, str], bytes]:
        record = self.disputes.get(dispute_id)
        if record is None:
            return self._error_response(
                ApiErrorCode.NOT_FOUND, f"Dispute {dispute_id!r} not found"
            )
        return self._json_response(200, record)


# ---------------------------------------------------------------------------
# Query & Pagination Helpers
# ---------------------------------------------------------------------------


def _q_first(query: Mapping[str, list[str]], key: str) -> str | None:
    vals = query.get(key)
    return vals[0] if vals else None


def _q_bool(query: Mapping[str, list[str]], key: str, *, default: bool) -> bool:
    raw = _q_first(query, key)
    if raw is None:
        return default
    return raw.lower() in ("true", "1", "yes")


def _paginate(
    items: list[dict[str, JsonValue]],
    query: Mapping[str, list[str]],
) -> tuple[list[dict[str, JsonValue]], str | None]:
    cursor_raw = _q_first(query, "cursor")
    limit_raw = _q_first(query, "limit")
    start = int(cursor_raw) if cursor_raw is not None else 0
    limit = int(limit_raw) if limit_raw is not None else DEFAULT_PAGE_LIMIT
    sliced = items[start : start + limit]
    next_cursor = str(start + limit) if (start + limit) < len(items) else None
    return sliced, next_cursor


def _as_list(val: object) -> list[JsonValue]:
    if isinstance(val, list):
        return list(val)
    return []


def _open_dispute_count(node: Mapping[str, JsonValue]) -> int:
    disputes = node.get("disputes")
    if isinstance(disputes, Mapping):
        cnt = disputes.get("open_count")
        if isinstance(cnt, int):
            return cnt
    return 0
