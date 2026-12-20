"""HTTP black-box conformance tests for Content-Addressed Artifacts.

Covers Stage 1.3 (media_type + slot size caps) and Stage 5.2 raw byte streaming
(`POST`, `HEAD`, `GET`), `ETag`, `Cache-Control: immutable`, `X-Expected-Sha256`
integrity checks (`ARTIFACT_HASH_MISMATCH`), deduplication, slot & global size
caps (`ARTIFACT_SIZE_EXCEEDED`), media-type validation (`ARTIFACT_MEDIA_TYPE_MISMATCH`),
and transactional idempotency.

Zero imports from `src/avgrs` are permitted.
"""

from __future__ import annotations

import http.client
import json
import urllib.parse
import uuid

from ._http import (
    API_PREFIX,
    MAX_ARTIFACT_BYTES,
    ApiClient,
    HttpResponse,
    advance_clock,
    advance_node_to_verified,
    assert_error,
    claim_lease_ok,
    get_clock,
    idempotency_key,
    make_artifact_ref,
    register_active_direction,
    sha256_hex,
    submit_proposal,
    upload_blob,
)


def test_artifact_upload_head_get_raw_binary_and_headers(
    proposer_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """POST/HEAD/GET streams raw bytes with ETag and Cache-Control: immutable."""
    # Include NUL bytes and invalid UTF-8 sequences to guarantee zero JSON/base64 wrap.
    raw = b"\x00\xff\xfe\x80AVGRS-RAW-BINARY-" + uuid.uuid4().bytes + b"\r\n\x00"
    digest = sha256_hex(raw)

    upload_resp = proposer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Expected-Sha256": digest,
        },
    )
    assert upload_resp.status in (200, 201), upload_resp.text()
    meta = upload_resp.json_dict()
    assert meta["sha256"] == digest
    assert meta["media_type"] == "application/octet-stream"
    assert meta["size_bytes"] == len(raw)
    assert isinstance(meta["created_at"], (int, float))

    # HEAD returns empty body with canonical immutable caching headers.
    head_resp = anon_client.head(f"{API_PREFIX}/artifacts/{digest}", auth=False)
    assert head_resp.status == 200, head_resp.text()
    assert head_resp.body == b""
    content_type = head_resp.header("content-type")
    assert content_type is not None and content_type.startswith(
        "application/octet-stream"
    )
    assert head_resp.header("content-length") == str(len(raw))
    assert head_resp.header("etag") == f'"{digest}"'
    cache_control = head_resp.header("cache-control")
    assert cache_control is not None and "immutable" in cache_control

    # GET streams exact byte-for-byte payload with identical headers.
    get_resp = anon_client.get(
        f"{API_PREFIX}/artifacts/{digest}",
        headers={"Accept": "*/*"},
        auth=False,
    )
    assert get_resp.status == 200, get_resp.text()
    assert get_resp.body == raw
    assert get_resp.header("content-length") == str(len(raw))
    assert get_resp.header("etag") == f'"{digest}"'
    get_cc = get_resp.header("cache-control")
    assert get_cc is not None and "immutable" in get_cc
    assert sha256_hex(get_resp.body) == digest


def test_artifact_missing_returns_404(anon_client: ApiClient) -> None:
    """HEAD and GET on a non-existent SHA-256 return 404 NOT_FOUND."""
    missing_sha = sha256_hex(f"never-uploaded-{uuid.uuid4().hex}".encode())

    head_resp = anon_client.head(f"{API_PREFIX}/artifacts/{missing_sha}", auth=False)
    assert head_resp.status == 404
    assert head_resp.body == b""

    get_resp = anon_client.get(f"{API_PREFIX}/artifacts/{missing_sha}", auth=False)
    assert_error(get_resp, 404, "NOT_FOUND")


def test_artifact_expected_sha256_mismatch_rejects_and_does_not_store(
    proposer_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Wrong X-Expected-Sha256 returns 400 ARTIFACT_HASH_MISMATCH without storing."""
    raw = f"hash-mismatch-payload-{uuid.uuid4().hex}".encode()
    actual_sha = sha256_hex(raw)
    wrong_sha = "0" * 64 if actual_sha != "0" * 64 else "f" * 64

    resp = proposer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw,
        headers={
            "Content-Type": "text/plain",
            "X-Expected-Sha256": wrong_sha,
        },
    )
    assert_error(resp, 400, "ARTIFACT_HASH_MISMATCH")

    # Failed upload must not have persisted the blob.
    head_resp = anon_client.head(f"{API_PREFIX}/artifacts/{actual_sha}", auth=False)
    assert head_resp.status == 404


def test_artifact_content_addressed_deduplication(
    proposer_client: ApiClient,
    evidencer_client: ApiClient,
) -> None:
    """Uploading identical bytes deduplicates atomically and returns the same sha256."""
    raw = f"dedup-content-{uuid.uuid4().hex}".encode()
    digest = sha256_hex(raw)

    r1 = proposer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw,
        headers={"Content-Type": "text/markdown"},
    )
    assert r1.status in (200, 201), r1.text()
    m1 = r1.json_dict()
    assert m1["sha256"] == digest

    r2 = evidencer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw,
        headers={"Content-Type": "text/markdown"},
    )
    assert r2.status in (200, 201), r2.text()
    m2 = r2.json_dict()
    assert m2["sha256"] == digest
    assert m2["size_bytes"] == len(raw)

    dl = proposer_client.get(
        f"{API_PREFIX}/artifacts/{digest}",
        headers={"Accept": "*/*"},
    )
    assert dl.status == 200
    assert dl.body == raw


def test_artifact_slot_size_cap_and_media_type_enforced_on_proposal_and_evidence(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
) -> None:
    """Direction slot `max_bytes` and `media_type` caps are enforced."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        input_slots=[
            {
                "name": "code_patch",
                "media_type": "text/x-diff",
                "max_bytes": 64,
                "required": True,
            }
        ],
        output_slots=[
            {
                "name": "metrics_json",
                "media_type": "application/json",
                "max_bytes": 128,
                "required": True,
            }
        ],
    )
    dir_id = direction["direction_id"]

    # 1) Input slot media_type mismatch -> 400 ARTIFACT_MEDIA_TYPE_MISMATCH.
    wrong_type_meta = upload_blob(
        proposer_client, b"plain text", media_type="text/plain"
    )
    bad_type_prop = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "wrong input media type"},
            "input_artifacts": [make_artifact_ref("code_patch", wrong_type_meta)],
        },
    )
    assert_error(bad_type_prop, 400, "ARTIFACT_MEDIA_TYPE_MISMATCH")

    # 2) Input slot size cap exceeded -> 413 ARTIFACT_SIZE_EXCEEDED.
    oversized_input_meta = upload_blob(
        proposer_client, b"x" * 65, media_type="text/x-diff"
    )
    oversized_prop = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "oversized input"},
            "input_artifacts": [make_artifact_ref("code_patch", oversized_input_meta)],
        },
    )
    assert_error(oversized_prop, 413, "ARTIFACT_SIZE_EXCEEDED")

    # 3) Valid input slot succeeds and advances to VERIFIED.
    valid_input_meta = upload_blob(
        proposer_client, b"--- a\n+++ b\n", media_type="text/x-diff"
    )
    _ = submit_proposal(
        proposer_client,
        dir_id,
        input_artifacts=[make_artifact_ref("code_patch", valid_input_meta)],
    )
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # 4) Evidence output slot media_type mismatch & size cap exceeded.
    lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-slot-check",
    )
    wrong_out_meta = upload_blob(
        evidencer_client, b"not json type", media_type="text/plain"
    )
    bad_out_type = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.5},
                "status": "OK",
            },
            "output_artifacts": [make_artifact_ref("metrics_json", wrong_out_meta)],
        },
        idem_key=idempotency_key("bad-out-type"),
    )
    assert_error(bad_out_type, 400, "ARTIFACT_MEDIA_TYPE_MISMATCH")

    oversized_out_bytes = json.dumps({"pad": "a" * 200}).encode("utf-8")
    assert len(oversized_out_bytes) > 128
    oversized_out_meta = upload_blob(
        evidencer_client, oversized_out_bytes, media_type="application/json"
    )
    bad_out_size = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.5},
                "status": "OK",
            },
            "output_artifacts": [make_artifact_ref("metrics_json", oversized_out_meta)],
        },
        idem_key=idempotency_key("bad-out-size"),
    )
    assert_error(bad_out_size, 413, "ARTIFACT_SIZE_EXCEEDED")


def test_artifact_global_100mib_size_cap_returns_413(
    proposer_client: ApiClient,
) -> None:
    """Uploading > 100 MiB raw bytes to POST /artifacts returns 413."""
    parsed = urllib.parse.urlsplit(proposer_client.base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    target = f"{parsed.path.rstrip('/')}{API_PREFIX}/artifacts"
    total_size = MAX_ARTIFACT_BYTES + 1

    conn: http.client.HTTPConnection
    if parsed.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=60.0)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=60.0)

    try:
        conn.putrequest("POST", target)
        conn.putheader("Accept", "application/json")
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(total_size))
        if proposer_client.token is not None:
            conn.putheader("Authorization", f"Bearer {proposer_client.token}")
        conn.endheaders()

        # Stream in 1 MiB chunks; tolerate early close when the server rejects 413
        # upfront based on Content-Length or mid-stream after crossing 100 MiB.
        chunk = b"\x00" * (1024 * 1024)
        remaining = total_size
        try:
            while remaining > 0:
                to_send = chunk if remaining >= len(chunk) else b"\x00" * remaining
                conn.send(to_send)
                remaining -= len(to_send)
        except (BrokenPipeError, ConnectionResetError):
            pass

        raw_resp = conn.getresponse()
        body = raw_resp.read()
        headers = {k.lower(): v for k, v in raw_resp.getheaders()}
    finally:
        conn.close()

    resp = HttpResponse(status=raw_resp.status, headers=headers, body=body)
    assert_error(resp, 413, "ARTIFACT_SIZE_EXCEEDED")


def test_artifact_upload_idempotency_replay_and_conflict(
    proposer_client: ApiClient,
) -> None:
    """POST /artifacts honors Idempotency-Key replay and flags payload conflicts."""
    key = idempotency_key("art-upload")
    raw1 = f"idempotent-blob-1-{uuid.uuid4().hex}".encode()
    raw2 = f"idempotent-blob-2-{uuid.uuid4().hex}".encode()

    r1 = proposer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw1,
        headers={"Content-Type": "application/octet-stream"},
        idem_key=key,
    )
    assert r1.status in (200, 201), r1.text()

    r2 = proposer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw1,
        headers={"Content-Type": "application/octet-stream"},
        idem_key=key,
    )
    assert r2.status in (200, 201), r2.text()
    assert r2.json_dict()["sha256"] == r1.json_dict()["sha256"]

    r3 = proposer_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=raw2,
        headers={"Content-Type": "application/octet-stream"},
        idem_key=key,
    )
    assert_error(r3, 409, "IDEMPOTENCY_CONFLICT")


def test_m6_artifact_created_at_uses_logical_test_clock(
    proposer_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """M6: Artifact `created_at` must come from injected Clock.now(), not wall clock."""
    t0 = float(get_clock(anon_client)["now"])
    m1 = upload_blob(
        proposer_client,
        f"clock-art-1-{uuid.uuid4().hex}".encode(),
        media_type="text/plain",
    )
    assert abs(float(m1["created_at"]) - t0) < 5.0

    advance_clock(anon_client, 500.0)
    t1 = float(get_clock(anon_client)["now"])
    m2 = upload_blob(
        proposer_client,
        f"clock-art-2-{uuid.uuid4().hex}".encode(),
        media_type="text/plain",
    )
    assert abs(float(m2["created_at"]) - t1) < 5.0
    assert float(m2["created_at"]) >= float(m1["created_at"]) + 499.0
