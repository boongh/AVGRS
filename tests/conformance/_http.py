"""Pure-stdlib black-box HTTP client and protocol helpers for AVGRS conformance.

CRITICAL INVARIANT: This module MUST NEVER import anything from `src/avgrs`.
It speaks strictly over HTTP using the Python standard library so the entire
`tests/conformance/` suite runs identically against Python M2-I and Rust v1.0.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import urllib.parse
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

API_PREFIX: str = "/api/v1"
MAX_ARTIFACT_BYTES: int = 100 * 1024 * 1024


def unique_id(prefix: str = "id") -> str:
    """Return a unique identifier matching `^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def idempotency_key(prefix: str = "idem") -> str:
    """Return a unique transactional `Idempotency-Key` header value."""
    return f"{prefix}-{uuid.uuid4().hex}"


def sha256_hex(data: bytes) -> str:
    """Return the lowercase 64-char hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Immutable raw HTTP response returned by `ApiClient`."""

    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        """Case-insensitive header lookup."""
        return self.headers.get(name.lower())

    def text(self) -> str:
        """Decode body as UTF-8 text."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> object:
        """Parse response body as JSON, asserting valid JSON."""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AssertionError(
                f"Expected JSON response (status={self.status}), got: {self.text()!r}"
            ) from exc

    def json_dict(self) -> dict[str, object]:
        """Parse response body as a JSON object (`dict`)."""
        parsed = self.json()
        assert isinstance(parsed, dict), (
            f"Expected JSON object (status={self.status}), "
            f"got {type(parsed).__name__}: {parsed!r}"
        )
        return parsed

    def error_code(self) -> str:
        """Extract `error.code` from a canonical Stage 5.1 error envelope."""
        body = self.json_dict()
        err = body.get("error")
        assert isinstance(err, dict), f"Missing 'error' object in {body!r}"
        code = err.get("code")
        assert isinstance(code, str), f"Missing string 'error.code' in {body!r}"
        return code


def assert_error(
    resp: HttpResponse,
    expected_status: int | tuple[int, ...],
    expected_code: str,
) -> dict[str, object]:
    """Assert HTTP status and canonical `{"error": {code, message, details}}` shape."""
    if isinstance(expected_status, int):
        assert resp.status == expected_status, (
            f"Expected HTTP {expected_status} ({expected_code}), "
            f"got {resp.status}: {resp.text()}"
        )
    else:
        assert resp.status in expected_status, (
            f"Expected HTTP in {expected_status} ({expected_code}), "
            f"got {resp.status}: {resp.text()}"
        )

    payload = resp.json_dict()
    assert set(payload.keys()) == {"error"}, (
        f"Error envelope must contain only 'error' key, got: {payload!r}"
    )
    err = payload["error"]
    assert isinstance(err, dict), f"'error' must be a JSON object, got: {err!r}"
    assert set(err.keys()) == {"code", "message", "details"}, (
        f"'error' must contain exactly code/message/details, got: {err!r}"
    )
    assert err["code"] == expected_code, (
        f"Expected error.code={expected_code!r}, got {err['code']!r} ({err!r})"
    )
    assert isinstance(err["message"], str) and len(err["message"]) > 0, (
        f"error.message must be a non-empty string, got: {err['message']!r}"
    )
    assert isinstance(err["details"], dict), (
        f"error.details must be a JSON object, got: {err['details']!r}"
    )
    return err


def _encode_query(params: Mapping[str, object] | None) -> str:
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []
    for key, val in params.items():
        if val is None:
            continue
        if isinstance(val, bool):
            pairs.append((key, "true" if val else "false"))
        elif isinstance(val, (list, tuple)):
            for item in val:
                if item is None:
                    continue
                if isinstance(item, bool):
                    pairs.append((key, "true" if item else "false"))
                else:
                    pairs.append((key, str(item)))
        else:
            pairs.append((key, str(val)))
    return urllib.parse.urlencode(pairs)


class ApiClient:
    """Minimal stdlib HTTP client for black-box AVGRS conformance testing."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid AVGRS_BASE_URL: {base_url!r}")
        self.base_url: str = base_url.rstrip("/")
        self._scheme: str = parsed.scheme
        self._host: str = parsed.hostname
        self._port: int = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._base_path: str = parsed.path.rstrip("/")
        self.token: str | None = token
        self.timeout: float = timeout

    def with_token(self, token: str | None) -> ApiClient:
        """Return a new `ApiClient` targeting the same server with another token."""
        return ApiClient(self.base_url, token=token, timeout=self.timeout)

    def _build_target(
        self,
        path: str,
        params: Mapping[str, object] | None = None,
    ) -> str:
        rel = path if path.startswith("/") else f"/{path}"
        full_path = f"{self._base_path}{rel}"
        query = _encode_query(params)
        return f"{full_path}?{query}" if query else full_path

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: object | None = None,
        raw_body: bytes | None = None,
        params: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        idem_key: str | None = None,
        auth: bool = True,
    ) -> HttpResponse:
        """Issue a raw HTTP request and return `HttpResponse` without raising on 4xx."""
        if json_body is not None and raw_body is not None:
            raise ValueError("Pass either json_body or raw_body, not both.")

        req_headers: dict[str, str] = {"Accept": "application/json"}
        if auth and self.token is not None:
            req_headers["Authorization"] = f"Bearer {self.token}"
        if idem_key is not None:
            req_headers["Idempotency-Key"] = idem_key

        body_bytes: bytes | None = None
        if json_body is not None:
            body_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        elif raw_body is not None:
            body_bytes = raw_body

        if headers:
            req_headers.update(headers)

        if body_bytes is not None and "Content-Length" not in {
            k.title(): v for k, v in req_headers.items()
        }:
            req_headers["Content-Length"] = str(len(body_bytes))

        target = self._build_target(path, params)
        conn: http.client.HTTPConnection
        if self._scheme == "https":
            conn = http.client.HTTPSConnection(
                self._host, self._port, timeout=self.timeout
            )
        else:
            conn = http.client.HTTPConnection(
                self._host, self._port, timeout=self.timeout
            )
        try:
            conn.request(method.upper(), target, body=body_bytes, headers=req_headers)
            raw_resp = conn.getresponse()
            resp_body = raw_resp.read()
            resp_headers = {k.lower(): v for k, v in raw_resp.getheaders()}
            return HttpResponse(
                status=raw_resp.status,
                headers=resp_headers,
                body=resp_body,
            )
        finally:
            conn.close()

    def get(
        self,
        path: str,
        *,
        params: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        auth: bool = True,
    ) -> HttpResponse:
        """Send an HTTP GET request."""
        return self.request("GET", path, params=params, headers=headers, auth=auth)

    def head(
        self,
        path: str,
        *,
        params: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        auth: bool = True,
    ) -> HttpResponse:
        """Send an HTTP HEAD request."""
        return self.request("HEAD", path, params=params, headers=headers, auth=auth)

    def post(
        self,
        path: str,
        *,
        json_body: object | None = None,
        raw_body: bytes | None = None,
        params: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        idem_key: str | None = None,
        auth: bool = True,
    ) -> HttpResponse:
        """Send an HTTP POST request."""
        return self.request(
            "POST",
            path,
            json_body=json_body,
            raw_body=raw_body,
            params=params,
            headers=headers,
            idem_key=idem_key,
            auth=auth,
        )

    def patch(
        self,
        path: str,
        *,
        json_body: object | None = None,
        params: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        idem_key: str | None = None,
        auth: bool = True,
    ) -> HttpResponse:
        """Send an HTTP PATCH request."""
        return self.request(
            "PATCH",
            path,
            json_body=json_body,
            params=params,
            headers=headers,
            idem_key=idem_key,
            auth=auth,
        )


def get_clock(client: ApiClient) -> dict[str, object]:
    """Read the server's deterministic `--test-clock` via `GET /api/v1/_test/clock`."""
    resp = client.get(f"{API_PREFIX}/_test/clock", auth=False)
    assert resp.status == 200, (
        f"GET /_test/clock failed ({resp.status}): {resp.text()}. "
        "Ensure target server was started with --test-clock."
    )
    data = resp.json_dict()
    assert set(data.keys()) == {"now"}, f"Unexpected GET /_test/clock payload: {data!r}"
    now = data["now"]
    assert isinstance(now, (int, float)) and not isinstance(now, bool), (
        f"Expected numeric 'now' in GET /_test/clock payload: {data!r}"
    )
    return data


def advance_clock(client: ApiClient, seconds: float) -> dict[str, object]:
    """Advance the server's deterministic `--test-clock` by `seconds`."""
    resp = client.post(
        f"{API_PREFIX}/_test/clock/advance",
        json_body={"seconds": seconds},
        auth=False,
    )
    assert resp.status == 200, (
        f"POST /_test/clock/advance failed ({resp.status}): {resp.text()}. "
        "Ensure target server was started with --test-clock."
    )
    data = resp.json_dict()
    assert "now" in data and "advanced_by" in data, (
        f"Unexpected clock payload: {data!r}"
    )
    return data


def make_direction_payload(
    *,
    direction_id: str | None = None,
    title: str = "Conformance Direction",
    description: str = "HTTP black-box conformance direction",
    runner_type: str | None = None,
    hypothesis_schema: dict[str, object] | None = None,
    verification_rubric: dict[str, object] | str | None = None,
    input_slots: list[dict[str, object]] | None = None,
    evidence_schema: dict[str, object] | None = None,
    output_slots: list[dict[str, object]] | None = None,
    acceptance_criteria: dict[str, object] | None = None,
    indexed_metrics: dict[str, dict[str, str]] | None = None,
    supersedes_direction_id: str | None = None,
    stage_ttls: dict[str, float] | None = None,
    appeal_cooldown_sec: float = 0.0,
    dispute_ttl: float = 3600.0,
    max_void_depth: int = 3,
    max_voids_per_node: int = 10,
    max_concurrent_leases: int = 1,
    max_lease_ttl: float = 900.0,
    required_evidence_count: int = 1,
    max_structural_parents: int = 2,
    allow_self_attestation: bool = False,
    metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a schema-valid `CreateDirectionRequest` JSON payload."""
    dir_id = direction_id if direction_id is not None else unique_id("dir")
    resolved_runner = (
        runner_type if runner_type is not None else f"avgrs.test/{unique_id('runner')}"
    )
    return {
        "direction_id": dir_id,
        "title": title,
        "description": description,
        "hypothesis_schema": hypothesis_schema
        if hypothesis_schema is not None
        else {
            "type": "object",
            "required": ["claim"],
            "properties": {
                "claim": {"type": "string", "minLength": 1},
                "notes": {"type": "string"},
            },
            "additionalProperties": True,
        },
        "verification_rubric": verification_rubric
        if verification_rubric is not None
        else {
            "checks": ["hypothesis_matches_bundle", "deterministic_repro"],
            "version": "1.0",
        },
        "execution_profile": {
            "runner_type": resolved_runner,
            "input_slots": input_slots
            if input_slots is not None
            else [
                {
                    "name": "candidate_bundle",
                    "media_type": "application/octet-stream",
                    "max_bytes": 1024 * 1024,
                    "required": True,
                    "description": "Self-contained candidate artifact bundle.",
                }
            ],
            "evidence_schema": evidence_schema
            if evidence_schema is not None
            else {
                "type": "object",
                "required": ["metrics", "status"],
                "properties": {
                    "metrics": {
                        "type": "object",
                        "required": ["primary_score"],
                        "properties": {
                            "primary_score": {"type": "number"},
                            "latency_ms": {"type": "number"},
                        },
                        "additionalProperties": True,
                    },
                    "status": {"type": "string"},
                    "failure_reason": {"type": ["string", "null"]},
                },
                "additionalProperties": True,
            },
            "output_slots": output_slots
            if output_slots is not None
            else [
                {
                    "name": "evidence_log",
                    "media_type": "application/json",
                    "max_bytes": 1024 * 1024,
                    "required": True,
                    "description": "Structured benchmark or assay output log.",
                }
            ],
        },
        "acceptance_criteria": acceptance_criteria
        if acceptance_criteria is not None
        else {
            "mode": "REVIEWER_LEASE",
            "instructions": "Independently re-verify pinned artifacts and metrics.",
        },
        "indexed_metrics": indexed_metrics
        if indexed_metrics is not None
        else {
            "primary_score": {
                "pointer": "/metrics/primary_score",
                "order": "desc",
            }
        },
        "supersedes_direction_id": supersedes_direction_id,
        "stage_ttls": stage_ttls
        if stage_ttls is not None
        else {
            "proposal_sec": 3600.0,
            "verified_sec": 3600.0,
            "evidenced_sec": 3600.0,
        },
        "appeal_cooldown_sec": appeal_cooldown_sec,
        "dispute_ttl": dispute_ttl,
        "max_void_depth": max_void_depth,
        "max_voids_per_node": max_voids_per_node,
        "max_concurrent_leases": max_concurrent_leases,
        "max_lease_ttl": max_lease_ttl,
        "required_evidence_count": required_evidence_count,
        "max_structural_parents": max_structural_parents,
        "allow_self_attestation": allow_self_attestation,
        "metadata": metadata if metadata is not None else {},
    }


def upload_blob(
    client: ApiClient,
    data: bytes,
    *,
    media_type: str = "application/octet-stream",
    expected_sha256: str | None = None,
    idem_key: str | None = None,
) -> dict[str, object]:
    """Upload raw bytes to `POST /api/v1/artifacts` and return `ArtifactMetadata`."""
    headers: dict[str, str] = {"Content-Type": media_type}
    if expected_sha256 is not None:
        headers["X-Expected-Sha256"] = expected_sha256
    resp = client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=data,
        headers=headers,
        idem_key=idem_key,
    )
    assert resp.status in (200, 201), (
        f"POST /artifacts failed ({resp.status}): {resp.text()}"
    )
    meta = resp.json_dict()
    assert meta["sha256"] == sha256_hex(data)
    assert meta["size_bytes"] == len(data)
    return meta


def make_artifact_ref(slot: str, meta: Mapping[str, object]) -> dict[str, object]:
    """Convert an `ArtifactMetadata` response into an `ArtifactRef` input dict."""
    return {
        "slot": slot,
        "sha256": meta["sha256"],
        "media_type": meta["media_type"],
        "size_bytes": meta["size_bytes"],
    }


def register_active_direction(
    admin_client: ApiClient,
    *,
    proposer_client: ApiClient | None = None,
    **direction_kwargs: object,
) -> dict[str, object]:
    """Create a Direction and approve it into `ACTIVE` if not auto-approved."""
    payload = make_direction_payload(**direction_kwargs)  # type: ignore[arg-type]
    creator = proposer_client if proposer_client is not None else admin_client
    create_resp = creator.post(f"{API_PREFIX}/directions", json_body=payload)
    assert create_resp.status == 201, (
        f"POST /directions failed ({create_resp.status}): {create_resp.text()}"
    )
    direction = create_resp.json_dict()
    direction_id = direction["direction_id"]
    if direction["status"] == "PENDING_APPROVAL":
        approve_resp = admin_client.post(
            f"{API_PREFIX}/directions/{direction_id}/approve",
            json_body={"reason": "conformance activation"},
        )
        assert approve_resp.status == 200, (
            f"POST /directions/{direction_id}/approve failed "
            f"({approve_resp.status}): {approve_resp.text()}"
        )
        direction = approve_resp.json_dict()
    assert direction["status"] == "ACTIVE", f"Expected ACTIVE, got: {direction!r}"
    return direction


def submit_proposal(
    client: ApiClient,
    direction_id: str,
    *,
    lineage_kind: str = "NOVEL",
    parents: list[dict[str, str]] | None = None,
    payload: dict[str, object] | None = None,
    input_artifacts: list[dict[str, object]] | None = None,
    informational_edges: list[dict[str, object]] | None = None,
    external_refs: list[str] | None = None,
    upload_default_bundle: bool = True,
    idem_key: str | None = None,
) -> dict[str, object]:
    """Submit a schema-valid `PROPOSAL` node and return `NodeDetailResponse`."""
    resolved_artifacts = input_artifacts
    if resolved_artifacts is None:
        if upload_default_bundle:
            bundle_bytes = f"candidate-bundle-{uuid.uuid4().hex}".encode()
            meta = upload_blob(
                client,
                bundle_bytes,
                media_type="application/octet-stream",
            )
            resolved_artifacts = [make_artifact_ref("candidate_bundle", meta)]
        else:
            resolved_artifacts = []

    body: dict[str, object] = {
        "lineage_kind": lineage_kind,
        "parents": parents if parents is not None else [],
        "payload": payload
        if payload is not None
        else {"claim": f"Hypothesis {uuid.uuid4().hex[:8]}"},
        "input_artifacts": resolved_artifacts,
        "informational_edges": informational_edges or [],
        "external_refs": external_refs or [],
    }
    resp = client.post(
        f"{API_PREFIX}/directions/{direction_id}/nodes",
        json_body=body,
        idem_key=idem_key,
    )
    assert resp.status == 201, (
        f"POST /directions/{direction_id}/nodes failed ({resp.status}): {resp.text()}"
    )
    return resp.json_dict()


def claim_lease(
    client: ApiClient,
    work_kind: str,
    *,
    direction_ids: list[str] | None = None,
    runner_types: list[str] | None = None,
    exclude_disputed: bool = False,
    requested_ttl_sec: float | None = None,
    worker_id: str | None = None,
    idem_key: str | None = None,
) -> HttpResponse:
    """Issue `POST /api/v1/leases/claim` and return the raw `HttpResponse`."""
    body: dict[str, object] = {
        "work_kind": work_kind,
        "worker_id": worker_id or unique_id("worker"),
        "exclude_disputed": exclude_disputed,
    }
    if direction_ids is not None:
        body["direction_ids"] = direction_ids
    if runner_types is not None:
        body["runner_types"] = runner_types
    if requested_ttl_sec is not None:
        body["requested_ttl_sec"] = requested_ttl_sec
    return client.post(
        f"{API_PREFIX}/leases/claim",
        json_body=body,
        idem_key=idem_key,
    )


def claim_lease_ok(
    client: ApiClient,
    work_kind: str,
    *,
    direction_ids: list[str] | None = None,
    runner_types: list[str] | None = None,
    exclude_disputed: bool = False,
    requested_ttl_sec: float | None = None,
    worker_id: str | None = None,
) -> dict[str, object]:
    """Claim a lease, assert HTTP 200, and return `LeaseClaimResponse`."""
    resp = claim_lease(
        client,
        work_kind,
        direction_ids=direction_ids,
        runner_types=runner_types,
        exclude_disputed=exclude_disputed,
        requested_ttl_sec=requested_ttl_sec,
        worker_id=worker_id,
    )
    assert resp.status == 200, (
        f"Expected 200 claiming {work_kind} lease, got {resp.status}: {resp.text()}"
    )
    return resp.json_dict()


def advance_node_to_verified(
    direction_id: str,
    *,
    auditor_client: ApiClient,
    verdict: str = "PASS",
    rubric_receipt: dict[str, object] | None = None,
    reason_code: str | None = None,
    worker_id: str = "auditor-worker",
) -> tuple[dict[str, object], dict[str, object]]:
    """Claim a `SEMANTIC_AUDIT` lease in `direction_id` and submit verdict."""
    lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[direction_id],
        worker_id=worker_id,
    )
    submit_body: dict[str, object] = {
        "claim_token": lease["claim_token"],
        "verdict": verdict,
        "rubric_receipt": rubric_receipt
        if rubric_receipt is not None
        else {"checks_passed": verdict == "PASS"},
    }
    if reason_code is not None:
        submit_body["reason_code"] = reason_code
    resp = auditor_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=submit_body,
        idem_key=idempotency_key("sem"),
    )
    assert resp.status == 200, (
        f"Semantic audit submit failed ({resp.status}): {resp.text()}"
    )
    return lease, resp.json_dict()


def advance_node_to_evidenced(
    direction_id: str,
    *,
    evidencer_client: ApiClient,
    primary_score: float = 0.85,
    status: str = "OK",
    evidence_payload: dict[str, object] | None = None,
    output_artifacts: list[dict[str, object]] | None = None,
    runner_types: list[str] | None = None,
    worker_id: str = "evidencer-worker",
) -> tuple[dict[str, object], dict[str, object]]:
    """Claim an `EVIDENCE_RUN` lease in `direction_id` and submit evidence."""
    lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[direction_id],
        runner_types=runner_types,
        worker_id=worker_id,
    )
    resolved_outputs = output_artifacts
    if resolved_outputs is None:
        log_bytes = json.dumps(
            {"score": primary_score, "status": status, "run": uuid.uuid4().hex}
        ).encode("utf-8")
        meta = upload_blob(evidencer_client, log_bytes, media_type="application/json")
        resolved_outputs = [make_artifact_ref("evidence_log", meta)]

    resolved_payload = (
        evidence_payload
        if evidence_payload is not None
        else {
            "metrics": {"primary_score": primary_score},
            "status": status,
            "failure_reason": None,
        }
    )
    resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "evidence_payload": resolved_payload,
            "output_artifacts": resolved_outputs,
            "receipt": {"runner": worker_id},
        },
        idem_key=idempotency_key("evid"),
    )
    assert resp.status == 200, f"Evidence submit failed ({resp.status}): {resp.text()}"
    return lease, resp.json_dict()


def advance_node_to_accepted(
    direction_id: str,
    *,
    reviewer_client: ApiClient,
    verdict: str = "PASS",
    review_receipt: dict[str, object] | None = None,
    reason_code: str | None = None,
    informational_edges: list[dict[str, object]] | None = None,
    worker_id: str = "reviewer-worker",
) -> tuple[dict[str, object], dict[str, object]]:
    """Claim an `ACCEPTANCE_REVIEW` lease in `direction_id` and submit verdict."""
    lease = claim_lease_ok(
        reviewer_client,
        "ACCEPTANCE_REVIEW",
        direction_ids=[direction_id],
        worker_id=worker_id,
    )
    submit_body: dict[str, object] = {
        "claim_token": lease["claim_token"],
        "verdict": verdict,
        "review_receipt": review_receipt
        if review_receipt is not None
        else {"verified_independently": verdict == "PASS"},
        "informational_edges": informational_edges or [],
    }
    if verdict == "FAIL":
        submit_body["rejection_scope"] = "EMPIRICAL_FAILURE"
    if reason_code is not None:
        submit_body["reason_code"] = reason_code
    resp = reviewer_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=submit_body,
        idem_key=idempotency_key("acc"),
    )
    assert resp.status == 200, (
        f"Acceptance submit failed ({resp.status}): {resp.text()}"
    )
    return lease, resp.json_dict()


def create_accepted_node(
    direction_id: str,
    *,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    primary_score: float = 0.85,
    lineage_kind: str = "NOVEL",
    parents: list[dict[str, str]] | None = None,
    payload: dict[str, object] | None = None,
    informational_edges: list[dict[str, object]] | None = None,
    acceptance_edges: list[dict[str, object]] | None = None,
    external_refs: list[str] | None = None,
) -> dict[str, object]:
    """Drive a new node end-to-end through `PROPOSAL->VERIFIED->EVIDENCED->ACCEPTED`."""
    created = submit_proposal(
        proposer_client,
        direction_id,
        lineage_kind=lineage_kind,
        parents=parents,
        payload=payload,
        informational_edges=informational_edges,
        external_refs=external_refs,
    )
    node_id = created["node_id"]
    advance_node_to_verified(direction_id, auditor_client=auditor_client)
    advance_node_to_evidenced(
        direction_id,
        evidencer_client=evidencer_client,
        primary_score=primary_score,
    )
    advance_node_to_accepted(
        direction_id,
        reviewer_client=reviewer_client,
        informational_edges=acceptance_edges,
    )
    detail_resp = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}")
    assert detail_resp.status == 200, (
        f"GET /nodes/{node_id} failed ({detail_resp.status}): {detail_resp.text()}"
    )
    detail = detail_resp.json_dict()
    assert detail["effective_stage"] == "ACCEPTED", f"Expected ACCEPTED: {detail!r}"
    return detail
