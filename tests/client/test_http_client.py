"""LOCKED M3-T: Pure-stdlib `AvgrsClient` HTTP integration tests."""

from __future__ import annotations

import io
from collections.abc import Iterator

import pytest

from avgrs.client import (
    AcceptanceInformationalEdge,
    ApiClientError,
    ApiErrorCode,
    ArtifactHead,
    ArtifactIntegrityError,
    ArtifactMetadata,
    ArtifactSlotSpec,
    AvgrsClient,
    DirectionMetricSpec,
    DirectionSpec,
    ExecutionProfileSpec,
    ExternalRefLookupResult,
    HealthStatus,
    LeaseExpiredError,
    LeaseReleaseResult,
    LeaseRenewResult,
    LeaseSubmitResult,
    MetricAggregation,
    Page,
    ProposalInformationalEdge,
    StageInvalidatedError,
    WorkItem,
    build_hidden_benchmark_direction_spec,
    build_starter_direction_spec,
)
from avgrs.core.types import (
    ArtifactRef,
    IndexedMetricSpec,
    InformationalRelation,
    LineageKind,
    MetricOrder,
    NodeStage,
    PinnedParent,
    StageTTLs,
)
from avgrs.protocol.schemas import (
    API_PREFIX,
    ARTIFACT_CACHE_CONTROL,
    PROTOCOL_VERSION,
    AuditVerdict,
    DirectionStatus,
    DisputeStatus,
    DisputeVerdict,
    GateSubmitOutcome,
    LineageDirection,
    WorkKind,
)

from ._mock_server import (
    MockAvgrsServer,
    SeededLeaseJob,
    make_node_detail,
    sha256_hex,
)


@pytest.fixture
def mock_server() -> Iterator[MockAvgrsServer]:
    with MockAvgrsServer() as srv:
        yield srv


@pytest.fixture
def client(mock_server: MockAvgrsServer) -> Iterator[AvgrsClient]:
    with AvgrsClient(
        mock_server.base_url,
        bearer_token="token-default",
        timeout_sec=5.0,
        chunk_size=1024,
    ) as cli:
        yield cli


def _make_direction_spec(
    direction_id: str = "dir-test-1",
    *,
    runner_type: str = "avgrs.official/test-runner-v1",
) -> DirectionSpec:
    return DirectionSpec(
        direction_id=direction_id,
        title=f"Direction {direction_id}",
        description="Offline mock test direction",
        hypothesis_schema={"type": "object", "required": ["title"]},
        verification_rubric="Check soundness.",
        execution_profile=ExecutionProfileSpec(
            runner_type=runner_type,
            input_slots=(
                ArtifactSlotSpec(
                    name="bundle",
                    media_type="application/octet-stream",
                    max_bytes=1024 * 1024,
                    required=True,
                ),
            ),
            evidence_schema={"type": "object", "required": ["metrics"]},
            output_slots=(
                ArtifactSlotSpec(
                    name="report",
                    media_type="application/json",
                    max_bytes=1024 * 1024,
                    required=False,
                ),
            ),
        ),
        indexed_metrics=(
            IndexedMetricSpec(
                name="primary_score",
                pointer="/metrics/primary_score",
                order=MetricOrder.DESC,
            ),
        ),
        stage_ttls=StageTTLs(
            proposal_sec=3600.0,
            verified_sec=3600.0,
            evidenced_sec=3600.0,
        ),
    )


# ---------------------------------------------------------------------------
# System & Test Clock
# ---------------------------------------------------------------------------


class TestSystemAndClock:
    def test_health_returns_structured_status(self, client: AvgrsClient):
        status = client.health()
        assert isinstance(status, HealthStatus)
        assert status.status == "ok"
        assert status.protocol_version == PROTOCOL_VERSION
        assert status.test_clock_enabled is True

    def test_get_test_clock_returns_logical_timestamp(self, client: AvgrsClient):
        t0 = client.get_test_clock()
        assert isinstance(t0, float)

        adv = client.advance_test_clock(60.0)
        assert adv["advanced_by"] == 60.0
        assert adv["now"] == pytest.approx(t0 + 60.0)

        t1 = client.get_test_clock()
        assert t1 == pytest.approx(t0 + 60.0)

    def test_advance_test_clock(self, client: AvgrsClient):
        resp = client.advance_test_clock(125.5)
        assert resp["advanced_by"] == 125.5
        assert isinstance(resp["now"], (int, float))

    def test_advance_test_clock_zero_is_valid_noop_read(self, client: AvgrsClient):
        t0 = client.get_test_clock()
        resp = client.advance_test_clock(0.0)
        assert resp["advanced_by"] == 0.0
        assert resp["now"] == pytest.approx(t0)
        assert client.get_test_clock() == pytest.approx(t0)

    def test_test_clock_disabled_returns_404_not_found(self):
        with (
            MockAvgrsServer(test_clock_enabled=False) as prod_srv,
            AvgrsClient(prod_srv.base_url, timeout_sec=5.0) as prod_cli,
        ):
            with pytest.raises(ApiClientError) as exc_get:
                prod_cli.get_test_clock()
            assert exc_get.value.status_code == 404
            assert exc_get.value.code is ApiErrorCode.NOT_FOUND

            with pytest.raises(ApiClientError) as exc_adv:
                prod_cli.advance_test_clock(0.0)
            assert exc_adv.value.status_code == 404
            assert exc_adv.value.code is ApiErrorCode.NOT_FOUND


# ---------------------------------------------------------------------------
# Direction CRUD & Immutable Field Rejection
# ---------------------------------------------------------------------------


class TestDirectionCrud:
    def test_direction_full_lifecycle_and_filters(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        spec_a = _make_direction_spec("dir-alpha", runner_type="org/runner-a")
        spec_b = _make_direction_spec("dir-beta", runner_type="org/runner-b")

        created_a = client.create_direction(spec_a, idempotency_key="idem-dir-a")
        assert created_a["direction_id"] == "dir-alpha"
        assert created_a["status"] == DirectionStatus.PENDING_APPROVAL.value

        # Idempotency-Key header propagated on create_direction
        post_reqs = mock_server.requests_for("POST", f"{API_PREFIX}/directions")
        assert post_reqs[-1].headers.get("idempotency-key") == "idem-dir-a"

        created_b = client.create_direction(spec_b)
        assert created_b["direction_id"] == "dir-beta"

        fetched = client.get_direction("dir-alpha")
        assert fetched["title"] == "Direction dir-alpha"

        approved = client.approve_direction("dir-alpha", reason="looks good")
        assert approved["status"] == DirectionStatus.ACTIVE.value

        denied = client.deny_direction("dir-beta", reason="incomplete rubric")
        assert denied["status"] == DirectionStatus.DENIED.value

        active_page = client.list_directions(
            status=DirectionStatus.ACTIVE,
            runner_type="org/runner-a",
        )
        assert isinstance(active_page, Page)
        assert [d["direction_id"] for d in active_page.items] == ["dir-alpha"]

        archived = client.archive_direction("dir-alpha", reason="superseded")
        assert archived["status"] == DirectionStatus.ARCHIVED.value

    def test_update_direction_config_prospective_and_immutable_guard(
        self, client: AvgrsClient
    ):
        spec = build_starter_direction_spec(direction_id="dir-cfg")
        client.create_direction(spec)

        updated = client.update_direction_config(
            "dir-cfg",
            {
                "appeal_cooldown_sec": 120.0,
                "max_lease_ttl": 1800.0,
                "metadata": {"owner": "team-x"},
            },
        )
        assert updated["appeal_cooldown_sec"] == 120.0
        assert updated["max_lease_ttl"] == 1800.0
        assert updated["metadata"] == {"owner": "team-x"}

        with pytest.raises(ApiClientError) as exc_info:
            client.update_direction_config(
                "dir-cfg",
                {"hypothesis_schema": {"type": "object"}},
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.code is ApiErrorCode.IMMUTABLE_FIELD

    def test_direction_spec_indexed_metrics_aggregation_serialization(self):
        base = _make_direction_spec("dir-agg-dto")
        spec = DirectionSpec(
            direction_id="dir-agg-dto",
            title="Aggregation Serialization",
            hypothesis_schema=base.hypothesis_schema,
            verification_rubric=base.verification_rubric,
            execution_profile=base.execution_profile,
            stage_ttls=base.stage_ttls,
            indexed_metrics=(
                IndexedMetricSpec(
                    name="default_metric",
                    pointer="/metrics/default",
                    order=MetricOrder.DESC,
                ),
                DirectionMetricSpec(
                    name="med_metric",
                    pointer="/metrics/med",
                    order=MetricOrder.DESC,
                    aggregation=MetricAggregation.MEDIAN,
                ),
                DirectionMetricSpec(
                    name="mean_metric",
                    pointer="/metrics/mean",
                    order=MetricOrder.ASC,
                    aggregation="mean",
                ),
                DirectionMetricSpec(
                    name="min_metric",
                    pointer="/metrics/min",
                    order=MetricOrder.ASC,
                    aggregation=MetricAggregation.MIN,
                ),
                DirectionMetricSpec(
                    name="max_metric",
                    pointer="/metrics/max",
                    order=MetricOrder.DESC,
                    aggregation="max",
                ),
            ),
        )
        payload = spec.to_create_payload()
        assert payload["indexed_metrics"] == {
            "default_metric": {"pointer": "/metrics/default", "order": "desc"},
            "med_metric": {
                "pointer": "/metrics/med",
                "order": "desc",
                "aggregation": "median",
            },
            "mean_metric": {
                "pointer": "/metrics/mean",
                "order": "asc",
                "aggregation": "mean",
            },
            "min_metric": {
                "pointer": "/metrics/min",
                "order": "asc",
                "aggregation": "min",
            },
            "max_metric": {
                "pointer": "/metrics/max",
                "order": "desc",
                "aggregation": "max",
            },
        }

        starter_payload = build_starter_direction_spec(
            metric_aggregation=MetricAggregation.MEAN
        ).to_create_payload()
        assert starter_payload["indexed_metrics"] == {
            "win_rate": {
                "pointer": "/win_rate",
                "order": "desc",
                "aggregation": "mean",
            }
        }
        gpu_payload = build_hidden_benchmark_direction_spec(
            metric_aggregation="max"
        ).to_create_payload()
        assert gpu_payload["indexed_metrics"] == {
            "primary_score": {
                "pointer": "/metrics/primary_score",
                "order": "desc",
                "aggregation": "max",
            }
        }

        with pytest.raises(ValueError, match="aggregation"):
            DirectionMetricSpec(
                name="bad",
                pointer="/metrics/bad",
                order=MetricOrder.DESC,
                aggregation="sum",
            )

    def test_create_direction_serializes_indexed_metric_aggregation(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        base = _make_direction_spec("dir-agg-http")
        spec = DirectionSpec(
            direction_id="dir-agg-http",
            title="HTTP Metric Aggregation",
            hypothesis_schema=base.hypothesis_schema,
            verification_rubric=base.verification_rubric,
            execution_profile=base.execution_profile,
            stage_ttls=base.stage_ttls,
            indexed_metrics=(
                DirectionMetricSpec(
                    name="accuracy",
                    pointer="/metrics/accuracy",
                    order=MetricOrder.DESC,
                    aggregation=MetricAggregation.MEDIAN,
                ),
                DirectionMetricSpec(
                    name="tier_3",
                    pointer="/metrics/tier_3",
                    order=MetricOrder.DESC,
                    aggregation=MetricAggregation.MEAN,
                ),
            ),
            required_evidence_count=3,
            max_concurrent_leases=3,
        )
        created = client.create_direction(spec)
        expected_metrics = {
            "accuracy": {
                "pointer": "/metrics/accuracy",
                "order": "desc",
                "aggregation": "median",
            },
            "tier_3": {
                "pointer": "/metrics/tier_3",
                "order": "desc",
                "aggregation": "mean",
            },
        }
        assert created["indexed_metrics"] == expected_metrics
        post_reqs = mock_server.requests_for("POST", f"{API_PREFIX}/directions")
        assert post_reqs[-1].json_body()["indexed_metrics"] == expected_metrics


# ---------------------------------------------------------------------------
# Streaming Raw-Byte Artifacts + SHA-256 Integrity
# ---------------------------------------------------------------------------


class TestArtifactsStreamingAndIntegrity:
    def test_upload_bytes_head_and_download_bytes(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        raw = b"\x00\x01binary-payload-chunk-" * 200
        digest = sha256_hex(raw)

        meta = client.upload_artifact(
            raw,
            media_type="application/octet-stream",
            expected_sha256=digest,
            idempotency_key="idem-art-1",
        )
        assert isinstance(meta, ArtifactMetadata)
        assert meta.sha256 == digest
        assert meta.media_type == "application/octet-stream"
        assert meta.size_bytes == len(raw)

        upload_reqs = mock_server.requests_for("POST", f"{API_PREFIX}/artifacts")
        assert upload_reqs[-1].body == raw
        assert upload_reqs[-1].headers.get("content-type") == "application/octet-stream"
        assert upload_reqs[-1].headers.get("x-expected-sha256") == digest
        assert upload_reqs[-1].headers.get("idempotency-key") == "idem-art-1"

        head_ok = client.head_artifact(digest)
        assert isinstance(head_ok, ArtifactHead)
        assert head_ok.exists is True
        assert head_ok.sha256 == digest
        assert head_ok.size_bytes == len(raw)
        assert head_ok.media_type == "application/octet-stream"
        assert head_ok.etag == f'"{digest}"'
        assert head_ok.cache_control == ARTIFACT_CACHE_CONTROL

        missing_sha = "0" * 64
        head_missing = client.head_artifact(missing_sha)
        assert head_missing.exists is False
        assert head_missing.sha256 == missing_sha

        downloaded = client.download_artifact(digest)
        assert downloaded == raw

    def test_upload_streaming_iterable_and_download_to_file_and_io(
        self, client: AvgrsClient, tmp_path
    ):
        chunks = [b"chunk-alpha-" * 100, b"chunk-beta-" * 150, b"chunk-gamma"]
        expected_bytes = b"".join(chunks)
        expected_sha = sha256_hex(expected_bytes)

        meta = client.upload_artifact(
            iter(chunks),
            media_type="application/gzip",
        )
        assert meta.sha256 == expected_sha
        assert meta.size_bytes == len(expected_bytes)

        dest_path = tmp_path / "downloaded.bin"
        written = client.download_artifact(expected_sha, dest=dest_path)
        assert written == len(expected_bytes)
        assert dest_path.read_bytes() == expected_bytes

        buf = io.BytesIO()
        written_io = client.download_artifact(expected_sha, dest=buf)
        assert written_io == len(expected_bytes)
        assert buf.getvalue() == expected_bytes

    def test_upload_from_path(self, client: AvgrsClient, tmp_path):
        src = tmp_path / "source.py"
        payload = b"def choose_move(board, legal_moves): return legal_moves[0]\n"
        src.write_bytes(payload)

        meta = client.upload_artifact(src, media_type="text/x-python")
        assert meta.sha256 == sha256_hex(payload)
        assert meta.size_bytes == len(payload)

    def test_upload_expected_sha256_mismatch_raises_api_error(
        self, client: AvgrsClient
    ):
        wrong_sha = "f" * 64
        with pytest.raises(ApiClientError) as exc_info:
            client.upload_artifact(
                b"real-bytes",
                media_type="application/octet-stream",
                expected_sha256=wrong_sha,
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.code is ApiErrorCode.ARTIFACT_HASH_MISMATCH

    def test_upload_server_digest_mismatch_raises_integrity_error(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        raw = b"honest-local-bytes"
        fake_sha = "a" * 64
        mock_server.tamper_next_upload_sha256(fake_sha)

        with pytest.raises(ArtifactIntegrityError) as exc_info:
            client.upload_artifact(raw, media_type="application/octet-stream")
        assert exc_info.value.expected_sha256 == sha256_hex(raw)
        assert exc_info.value.actual_sha256 == fake_sha

    def test_download_sha256_mismatch_raises_integrity_error_and_cleans_dest(
        self, mock_server: MockAvgrsServer, client: AvgrsClient, tmp_path
    ):
        good_bytes = b"verified-content-12345"
        bad_bytes = b"tampered-content-99999"
        good_sha = mock_server.seed_blob(good_bytes)
        mock_server.corrupt_artifact_download(good_sha, bad_bytes)

        with pytest.raises(ArtifactIntegrityError) as exc_info:
            client.download_artifact(good_sha)
        assert exc_info.value.expected_sha256 == good_sha
        assert exc_info.value.actual_sha256 == sha256_hex(bad_bytes)

        dest = tmp_path / "must_not_persist.bin"
        with pytest.raises(ArtifactIntegrityError):
            client.download_artifact(good_sha, dest=dest)
        assert not dest.exists()

        # Explicit opt-out allows unverified raw bytes
        raw = client.download_artifact(good_sha, verify_sha256=False)
        assert raw == bad_bytes


# ---------------------------------------------------------------------------
# Cursor Pagination
# ---------------------------------------------------------------------------


class TestCursorPagination:
    def test_list_directions_cursor_pagination(self, client: AvgrsClient):
        for idx in range(5):
            client.create_direction(_make_direction_spec(f"dir-page-{idx}"))

        collected: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            page = client.list_directions(cursor=cursor, limit=2)
            assert isinstance(page, Page)
            collected.extend(str(item["direction_id"]) for item in page.items)
            pages += 1
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

        assert pages == 3
        assert collected == [f"dir-page-{i}" for i in range(5)]

    def test_list_nodes_cursor_pagination(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        for idx in range(5):
            mock_server.seed_node(
                make_node_detail(
                    node_id=f"n-{idx}",
                    direction_id="dir-p",
                    base_stage=NodeStage.ACCEPTED,
                )
            )

        seen: list[str] = []
        cursor: str | None = None
        while True:
            page = client.list_nodes(
                "dir-p",
                stage=NodeStage.ACCEPTED,
                cursor=cursor,
                limit=2,
            )
            seen.extend(str(item["node_id"]) for item in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

        assert seen == [f"n-{i}" for i in range(5)]


# ---------------------------------------------------------------------------
# Structured ApiClientError Parsing & Auth Header
# ---------------------------------------------------------------------------


class TestStructuredErrorsAndAuth:
    def test_stage_invalidated_parses_to_specific_subclass(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.queue_error(
            "POST",
            f"{API_PREFIX}/leases/lease-9/renew",
            code=ApiErrorCode.STAGE_INVALIDATED,
            message="Stage rolled back by dispute",
            details={"lease_id": "lease-9", "pinned_tx_id": "tx-42"},
        )
        with pytest.raises(StageInvalidatedError) as exc_info:
            client.renew_lease("lease-9", claim_token="tok-9")

        err = exc_info.value
        assert isinstance(err, ApiClientError)
        assert err.status_code == 409
        assert err.code is ApiErrorCode.STAGE_INVALIDATED
        assert err.lease_id == "lease-9"
        assert err.pinned_tx_id == "tx-42"
        assert err.details["pinned_tx_id"] == "tx-42"

    def test_lease_expired_parses_to_specific_subclass(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.queue_error(
            "POST",
            f"{API_PREFIX}/leases/lease-exp/renew",
            code=ApiErrorCode.LEASE_EXPIRED,
            message="Lease deadline passed",
            details={"lease_id": "lease-exp"},
        )
        with pytest.raises(LeaseExpiredError) as exc_info:
            client.renew_lease("lease-exp", claim_token="tok-exp")

        err = exc_info.value
        assert isinstance(err, ApiClientError)
        assert err.status_code == 409
        assert err.code is ApiErrorCode.LEASE_EXPIRED
        assert err.lease_id == "lease-exp"

    def test_unauthorized_error_and_bearer_header_propagation(
        self, mock_server: MockAvgrsServer
    ):
        mock_server.require_auth = True

        with AvgrsClient(mock_server.base_url, bearer_token=None) as anon:
            with pytest.raises(ApiClientError) as exc_info:
                anon.list_directions()
            assert exc_info.value.status_code == 401
            assert exc_info.value.code is ApiErrorCode.UNAUTHORIZED

        with AvgrsClient(mock_server.base_url, bearer_token="token-admin") as authed:
            page = authed.list_directions()
            assert isinstance(page, Page)
            reqs = mock_server.requests_for("GET", f"{API_PREFIX}/directions")
            assert reqs[-1].headers.get("authorization") == "Bearer token-admin"


# ---------------------------------------------------------------------------
# Automatic Idempotency-Key Propagation & Lease Operations
# ---------------------------------------------------------------------------


class TestLeaseOperationsAndIdempotency:
    def test_claim_returns_none_on_204_and_work_item_on_200(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        empty = client.claim_lease(
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="worker-1",
            runner_types=["avgrs.official/test-runner-v1"],
            exclude_disputed=True,
        )
        assert empty is None

        art_sha = mock_server.seed_blob(b"bundle-bytes", media_type="application/gzip")
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                runner_type="avgrs.official/test-runner-v1",
                node_id="node-1",
                pinned_tx_id="tx-2",
                artifacts=[
                    {
                        "slot": "candidate_bundle",
                        "sha256": art_sha,
                        "media_type": "application/gzip",
                        "size_bytes": 12,
                    }
                ],
                lease_id="lease-abc",
                claim_token="tok-abc",
            )
        )

        item = client.claim_lease(
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="worker-1",
            direction_ids=["dir-1"],
            runner_types=["avgrs.official/test-runner-v1"],
            exclude_disputed=True,
            requested_ttl_sec=180.0,
        )
        assert isinstance(item, WorkItem)
        assert item.lease_id == "lease-abc"
        assert item.claim_token == "tok-abc"
        assert item.pinned_tx_id == "tx-2"
        assert item.work_kind is WorkKind.EVIDENCE_RUN
        ref = item.artifact_by_slot("candidate_bundle")
        assert ref is not None
        assert ref.sha256 == art_sha

        renewed = client.renew_lease(
            item.lease_id,
            claim_token=item.claim_token,
            extend_sec=240.0,
        )
        assert isinstance(renewed, LeaseRenewResult)
        assert renewed.lease_id == "lease-abc"
        assert renewed.pinned_tx_id == "tx-2"

        released = client.release_lease(
            item.lease_id,
            claim_token=item.claim_token,
            reason="transient host fault",
            retry_after_sec=15.0,
        )
        assert isinstance(released, LeaseReleaseResult)
        assert released.lease_id == "lease-abc"
        assert released.released is True

    def test_submit_lease_auto_generates_idempotency_key_and_detects_conflict(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                node_id="node-1",
                pinned_tx_id="tx-2",
                lease_id="lease-idem",
                claim_token="tok-idem",
            )
        )
        item = client.claim_lease(work_kind=WorkKind.EVIDENCE_RUN, worker_id="w-1")
        assert item is not None

        # Auto-generated Idempotency-Key when omitted
        res = client.submit_lease(
            item.lease_id,
            claim_token=item.claim_token,
            payload={"evidence_payload": {"status": "COMPLETED", "score": 0.9}},
        )
        assert isinstance(res, LeaseSubmitResult)
        assert res.gate_outcome is GateSubmitOutcome.COMMIT
        assert res.effective_stage is NodeStage.EVIDENCED

        submit_reqs = mock_server.requests_for(
            "POST", f"{API_PREFIX}/leases/lease-idem/submit"
        )
        assert len(submit_reqs) == 1
        auto_key = submit_reqs[0].headers.get("idempotency-key")
        assert auto_key is not None and len(auto_key) >= 16
        assert submit_reqs[0].json_body()["claim_token"] == "tok-idem"

        # Explicit key: identical retry replays cleanly, mutated body -> 409 conflict
        explicit_payload = {"evidence_payload": {"status": "COMPLETED", "score": 0.95}}
        first = client.submit_lease(
            item.lease_id,
            claim_token=item.claim_token,
            payload=explicit_payload,
            idempotency_key="fixed-idem-key",
        )
        replay = client.submit_lease(
            item.lease_id,
            claim_token=item.claim_token,
            payload=explicit_payload,
            idempotency_key="fixed-idem-key",
        )
        assert replay.tx_ids == first.tx_ids

        with pytest.raises(ApiClientError) as exc_info:
            client.submit_lease(
                item.lease_id,
                claim_token=item.claim_token,
                payload={"evidence_payload": {"status": "COMPLETED", "score": 0.1}},
                idempotency_key="fixed-idem-key",
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code is ApiErrorCode.IDEMPOTENCY_CONFLICT

    def test_submit_lease_item18_replay_after_rollback_and_4xx_not_cached(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                node_id="node-item18",
                pinned_tx_id="tx-item18-ver",
                lease_id="lease-item18",
                claim_token="tok-item18",
            )
        )
        item = client.claim_lease(work_kind=WorkKind.EVIDENCE_RUN, worker_id="w-18")
        assert item is not None

        payload = {"evidence_payload": {"status": "COMPLETED", "score": 0.91}}

        # 1. Failed 4xx response must NOT be cached under the Idempotency-Key
        with pytest.raises(ApiClientError) as exc_4xx:
            client.submit_lease(
                item.lease_id,
                claim_token="wrong-claim-token",
                payload=payload,
                idempotency_key="idem-item18-key",
            )
        assert exc_4xx.value.status_code == 403
        assert exc_4xx.value.code is ApiErrorCode.INVALID_CLAIM_TOKEN
        assert len(mock_server.submissions) == 0

        # 2. Valid retry with the SAME key succeeds and caches the committed 2xx
        first = client.submit_lease(
            item.lease_id,
            claim_token=item.claim_token,
            payload=payload,
            idempotency_key="idem-item18-key",
        )
        assert first.gate_outcome is GateSubmitOutcome.COMMIT
        assert first.effective_stage is NodeStage.EVIDENCED
        assert len(mock_server.submissions) == 1

        # 3. Roll back / invalidate the lease after commit (Item 18)
        assert mock_server.invalidate_lease(item.lease_id) is True

        # 4. Identical replay with same Idempotency-Key returns original 2xx
        #    before lease/stage checks and applies zero side effects
        replayed = client.submit_lease(
            item.lease_id,
            claim_token=item.claim_token,
            payload=payload,
            idempotency_key="idem-item18-key",
        )
        assert replayed.tx_ids == first.tx_ids
        assert replayed.effective_stage is first.effective_stage
        assert len(mock_server.submissions) == 1

        # 5. Reusing the same key with a different body -> 409 IDEMPOTENCY_CONFLICT
        with pytest.raises(ApiClientError) as exc_conflict:
            client.submit_lease(
                item.lease_id,
                claim_token=item.claim_token,
                payload={"evidence_payload": {"status": "COMPLETED", "score": 0.12}},
                idempotency_key="idem-item18-key",
            )
        assert exc_conflict.value.status_code == 409
        assert exc_conflict.value.code is ApiErrorCode.IDEMPOTENCY_CONFLICT

        # 6. A fresh Idempotency-Key against the invalidated lease fails 409
        with pytest.raises(StageInvalidatedError) as exc_inv:
            client.submit_lease(
                item.lease_id,
                claim_token=item.claim_token,
                payload=payload,
                idempotency_key="idem-item18-fresh-key",
            )
        assert exc_inv.value.status_code == 409
        assert exc_inv.value.code is ApiErrorCode.STAGE_INVALIDATED

    def test_typed_submit_helpers_send_canonical_wire_bodies(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        for kind, lid in [
            (WorkKind.SEMANTIC_AUDIT, "l-sem"),
            (WorkKind.EVIDENCE_RUN, "l-ev"),
            (WorkKind.ACCEPTANCE_REVIEW, "l-acc"),
            (WorkKind.DISPUTE_REVIEW, "l-disp"),
        ]:
            mock_server.seed_lease_job(
                SeededLeaseJob(
                    work_kind=kind,
                    direction_id="dir-1",
                    node_id="node-1",
                    pinned_tx_id="tx-1",
                    lease_id=lid,
                    claim_token=f"tok-{lid}",
                    dispute_status=(
                        DisputeStatus.DISMISSED
                        if kind is WorkKind.DISPUTE_REVIEW
                        else None
                    ),
                )
            )

        sem_item = client.claim_lease(work_kind=WorkKind.SEMANTIC_AUDIT, worker_id="w")
        assert sem_item is not None
        client.submit_semantic_audit(
            sem_item.lease_id,
            claim_token=sem_item.claim_token,
            verdict=AuditVerdict.PASS,
            rubric_receipt={"checked": True},
        )

        ev_item = client.claim_lease(work_kind=WorkKind.EVIDENCE_RUN, worker_id="w")
        assert ev_item is not None
        out_ref = ArtifactRef(
            slot="report",
            sha256="b" * 64,
            media_type="application/json",
            size_bytes=42,
        )
        client.submit_evidence(
            ev_item.lease_id,
            claim_token=ev_item.claim_token,
            evidence_payload={"score": 0.8},
            output_artifacts=(out_ref,),
            receipt={"runner": "test"},
        )

        acc_item = client.claim_lease(
            work_kind=WorkKind.ACCEPTANCE_REVIEW, worker_id="w"
        )
        assert acc_item is not None
        client.submit_acceptance_review(
            acc_item.lease_id,
            claim_token=acc_item.claim_token,
            verdict=AuditVerdict.PASS,
            review_receipt={"reverified": True},
            informational_edges=(
                AcceptanceInformationalEdge(
                    target_node_id="node-0",
                    relation=InformationalRelation.SUPPORTS,
                ),
            ),
        )

        disp_item = client.claim_lease(work_kind=WorkKind.DISPUTE_REVIEW, worker_id="w")
        assert disp_item is not None
        disp_res = client.submit_dispute_review(
            disp_item.lease_id,
            claim_token=disp_item.claim_token,
            verdict=DisputeVerdict.DISMISS,
            dismissal_kind="GOOD_FAITH",
            reason_code="INSUFFICIENT_EVIDENCE",
            adjudication_receipt={"notes": "ok"},
        )
        assert disp_res.dispute_status is DisputeStatus.DISMISSED
        assert len(mock_server.submissions) == 4
        body = mock_server.submissions[-1]["body"]
        assert isinstance(body, dict)
        assert body["dismissal_kind"] == "GOOD_FAITH"
        assert "frivolous" not in body


# ---------------------------------------------------------------------------
# Nodes, Frontier, Graph, Lineage, Subgraph, Edges, ExternalRefs, Disputes
# ---------------------------------------------------------------------------


class TestGraphFrontierLineageExternalRefsAndDisputes:
    def test_create_node_get_node_and_events(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        parent = make_node_detail(
            node_id="node-root",
            direction_id="dir-g",
            base_stage=NodeStage.ACCEPTED,
            head_tx_id="tx-root-acc",
            metrics={"primary_score": 0.72},
        )
        mock_server.seed_node(parent)

        art_ref = ArtifactRef(
            slot="bundle",
            sha256="c" * 64,
            media_type="application/octet-stream",
            size_bytes=10,
        )
        created = client.create_node(
            "dir-g",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("node-root", "tx-root-acc"),),
            payload={"title": "Child improvement"},
            input_artifacts=(art_ref,),
            informational_edges=(
                ProposalInformationalEdge(
                    target_node_id="node-root",
                    relation=InformationalRelation.REVISES,
                ),
            ),
            external_refs=("https://arxiv.org/abs/1612.00796",),
            idempotency_key="idem-node-1",
        )
        node_id = str(created["node_id"])
        fetched = client.get_node(node_id)
        assert fetched["node_id"] == node_id
        assert fetched["external_refs"] == ["arxiv:1612.00796"]

        events = client.get_node_events(node_id)
        assert events["node_id"] == node_id
        assert len(events["events"]) == 1  # type: ignore[arg-type]

    def test_frontier_graph_lineage_subgraph_edges_and_external_refs(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        n1 = make_node_detail(
            node_id="n1",
            direction_id="dir-q",
            base_stage=NodeStage.ACCEPTED,
            head_tx_id="tx-n1",
            metrics={"primary_score": 0.75},
            external_refs=["arxiv:1612.00796"],
        )
        n2 = make_node_detail(
            node_id="n2",
            direction_id="dir-q",
            lineage_kind=LineageKind.EXPLOIT,
            parents=[{"parent_node_id": "n1", "parent_tx_id": "tx-n1"}],
            base_stage=NodeStage.ACCEPTED,
            head_tx_id="tx-n2",
            metrics={"primary_score": 0.91},
            disputes={"open_count": 1, "contested_tx_ids": ["tx-n2"]},
            external_refs=["arxiv:1612.00796"],
        )
        n3 = make_node_detail(
            node_id="n3",
            direction_id="dir-other",
            base_stage=NodeStage.ACCEPTED,
            head_tx_id="tx-n3",
            external_refs=["arxiv:1612.00796"],
        )
        mock_server.seed_node(n1)
        mock_server.seed_node(n2)
        mock_server.seed_node(n3)
        mock_server.seed_edge(
            {
                "edge_id": "e-1",
                "source_node_id": "n2",
                "source_direction_id": "dir-q",
                "target_node_id": "n3",
                "target_direction_id": "dir-other",
                "relation": InformationalRelation.SUPPORTS.value,
                "source_tx_id": "tx-n2",
                "target_tx_id": "tx-n3",
                "active": True,
            }
        )

        # Frontier sorted DESC, including disputed
        frontier = client.get_frontier(
            "dir-q",
            sort_by="primary_score",
            order=MetricOrder.DESC,
            exclude_tainted=True,
            exclude_disputed=False,
        )
        assert [n["node_id"] for n in frontier.items] == ["n2", "n1"]

        # Frontier excluding disputed skips n2
        clean_frontier = client.get_frontier(
            "dir-q",
            sort_by="primary_score",
            order=MetricOrder.DESC,
            exclude_disputed=True,
        )
        assert [n["node_id"] for n in clean_frontier.items] == ["n1"]

        # Direction graph export
        graph = client.get_graph("dir-q", include_informational=True)
        assert graph["direction_id"] == "dir-q"
        assert len(graph["structural_edges"]) == 1  # type: ignore[arg-type]
        assert len(graph["informational_edges"]) == 1  # type: ignore[arg-type]

        # Lineage neighborhood
        lineage = client.get_lineage(
            "n2",
            direction=LineageDirection.ANCESTORS,
            depth=2,
            include_informational=True,
        )
        assert lineage["seed_node_ids"] == ["n2"]
        assert {n["node_id"] for n in lineage["nodes"]} >= {"n1", "n2"}  # type: ignore[union-attr]

        # Multi-seed subgraph
        subgraph = client.query_subgraph(
            ["n1", "n3"],
            depth=2,
            include_informational=True,
            include_cross_direction=True,
        )
        assert subgraph["seed_node_ids"] == ["n1", "n3"]
        assert len(subgraph["nodes"]) >= 2  # type: ignore[arg-type]

        # Edge listing
        edges_page = client.list_edges(
            relation=InformationalRelation.SUPPORTS,
            direction_id="dir-q",
            include_inactive=False,
        )
        assert len(edges_page.items) == 1
        assert edges_page.items[0]["edge_id"] == "e-1"

        # Cross-Direction external reference lookup
        ext = client.lookup_external_ref("https://arxiv.org/abs/1612.00796")
        assert isinstance(ext, ExternalRefLookupResult)
        assert ext.canonical_uri == "arxiv:1612.00796"
        assert {hit["node_id"] for hit in ext.items} == {"n1", "n2", "n3"}

    def test_dispute_open_list_and_get(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_node(
            make_node_detail(
                node_id="node-disp",
                direction_id="dir-d",
                base_stage=NodeStage.ACCEPTED,
                head_tx_id="tx-acc",
            )
        )
        opened = client.open_dispute(
            "node-disp",
            target_tx_id="tx-acc",
            reason_code="FORGED_METRICS",
            rationale="Independent re-run produced 0.12 instead of 0.99",
            idempotency_key="idem-disp-1",
        )
        dispute_id = str(opened["dispute_id"])
        assert opened["status"] == DisputeStatus.OPEN.value

        listed = client.list_disputes(
            direction_id="dir-d",
            status=DisputeStatus.OPEN,
            node_id="node-disp",
        )
        assert [d["dispute_id"] for d in listed.items] == [dispute_id]

        detail = client.get_dispute(dispute_id)
        assert detail["dispute_id"] == dispute_id
        assert detail["target_tx_id"] == "tx-acc"
