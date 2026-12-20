"""LOCKED M3-T: `LeaseWorker` heartbeat, cancellation, and failure-isolation tests."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import pytest

from avgrs.client import (
    AvgrsClient,
    CandidateExecutionFailure,
    LeaseExpiredError,
    LeaseWorker,
    RunnerInfraError,
    StageInvalidatedError,
    SubmissionPayload,
    WorkerConfig,
    WorkerTickResult,
    WorkerTickStatus,
    WorkItem,
)
from avgrs.core.types import ArtifactRef, NodeStage
from avgrs.protocol.schemas import API_PREFIX, GateSubmitOutcome, WorkKind

from ._mock_server import (
    MockAvgrsServer,
    SeededLeaseJob,
    make_work_item,
)


@pytest.fixture
def mock_server() -> Iterator[MockAvgrsServer]:
    with MockAvgrsServer() as srv:
        yield srv


@pytest.fixture
def client(mock_server: MockAvgrsServer) -> Iterator[AvgrsClient]:
    with AvgrsClient(
        mock_server.base_url,
        bearer_token="token-evidencer",
        timeout_sec=5.0,
    ) as cli:
        yield cli


def _worker_config(
    *,
    work_kind: WorkKind = WorkKind.EVIDENCE_RUN,
    runner_types: tuple[str, ...] | None = ("avgrs.official/test-v1",),
    exclude_disputed: bool = False,
    renew_interval_sec: float = 0.05,
    poll_interval_sec: float = 0.05,
    infra_retry_after_sec: float = 30.0,
) -> WorkerConfig:
    return WorkerConfig(
        work_kind=work_kind,
        worker_id="worker-test-1",
        runner_types=runner_types,
        exclude_disputed=exclude_disputed,
        requested_ttl_sec=60.0,
        renew_interval_sec=renew_interval_sec,
        poll_interval_sec=poll_interval_sec,
        infra_retry_after_sec=infra_retry_after_sec,
    )


class TestLeaseWorkerLifecycle:
    def test_idle_tick_on_204_no_content(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        handler_called = False

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            nonlocal handler_called
            handler_called = True
            return SubmissionPayload(body={"evidence_payload": {}})

        worker = LeaseWorker(client, _worker_config(), handler)
        result = worker.run_once()

        assert result.status is WorkerTickStatus.IDLE
        assert result.lease_id is None
        assert result.node_id is None
        assert result.submit_result is None
        assert result.release_result is None
        assert handler_called is False
        assert len(mock_server.requests_for("POST", f"{API_PREFIX}/leases/claim")) == 1

    def test_claim_renew_heartbeat_and_submit_lifecycle(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                runner_type="avgrs.official/test-v1",
                node_id="node-42",
                pinned_tx_id="tx-42",
                lease_id="lease-hb-1",
                claim_token="tok-hb-1",
            )
        )
        saw_cancel = False

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            nonlocal saw_cancel
            assert item.lease_id == "lease-hb-1"
            assert item.node_id == "node-42"
            # Wait for at least one background RENEW heartbeat to land
            renewed = mock_server.wait_for_renew(item.lease_id, count=1, timeout=3.0)
            assert renewed is True
            saw_cancel = cancel.is_set()
            return SubmissionPayload(
                body={
                    "evidence_payload": {"status": "COMPLETED", "score": 0.92},
                    "output_artifacts": [],
                },
                idempotency_key="idem-hb-submit-1",
            )

        worker = LeaseWorker(client, _worker_config(renew_interval_sec=0.04), handler)
        result = worker.run_once()

        assert saw_cancel is False
        assert result.status is WorkerTickStatus.SUBMITTED
        assert result.lease_id == "lease-hb-1"
        assert result.node_id == "node-42"
        assert result.submit_result is not None
        assert result.submit_result.gate_outcome is GateSubmitOutcome.COMMIT
        assert result.submit_result.effective_stage is NodeStage.EVIDENCED

        # Verify CLAIM -> >=1 RENEW -> 1 SUBMIT with Idempotency-Key
        assert mock_server.renew_count("lease-hb-1") >= 1
        submit_reqs = mock_server.requests_for(
            "POST", f"{API_PREFIX}/leases/lease-hb-1/submit"
        )
        assert len(submit_reqs) == 1
        assert submit_reqs[0].headers.get("idempotency-key") == "idem-hb-submit-1"
        assert submit_reqs[0].json_body()["claim_token"] == "tok-hb-1"

        # Confirm heartbeat thread stopped cleanly after run_once()
        count_after = mock_server.renew_count("lease-hb-1")
        time.sleep(0.12)
        assert mock_server.renew_count("lease-hb-1") == count_after


class TestLeaseWorkerCancellation:
    def test_early_cancellation_on_409_stage_invalidated_during_renew(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                runner_type="avgrs.official/test-v1",
                node_id="node-inv",
                pinned_tx_id="tx-inv",
                lease_id="lease-inv",
                claim_token="tok-inv",
            )
        )
        mock_server.renew_invalidate_after("lease-inv", after_calls=1)

        cancel_observed = threading.Event()

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            if cancel.wait(timeout=3.0):
                cancel_observed.set()
            return SubmissionPayload(body={"evidence_payload": {"status": "COMPLETED"}})

        worker = LeaseWorker(client, _worker_config(renew_interval_sec=0.03), handler)
        result = worker.run_once()

        assert cancel_observed.is_set()
        assert result.status is WorkerTickStatus.CANCELLED
        assert result.lease_id == "lease-inv"
        assert isinstance(result.error, StageInvalidatedError)
        assert result.submit_result is None
        assert (
            len(
                mock_server.requests_for(
                    "POST", f"{API_PREFIX}/leases/lease-inv/submit"
                )
            )
            == 0
        )
        assert (
            len(
                mock_server.requests_for(
                    "POST", f"{API_PREFIX}/leases/lease-inv/release"
                )
            )
            == 0
        )

    def test_early_cancellation_on_409_lease_expired_during_renew(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        work_item = make_work_item(
            lease_id="lease-exp-hb",
            claim_token="tok-exp-hb",
            node_id="node-exp-hb",
            pinned_tx_id="tx-exp-hb",
        )
        mock_server.seed_active_lease(work_item)
        mock_server.renew_expire_after("lease-exp-hb", after_calls=0)

        cancel_observed = threading.Event()

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            if cancel.wait(timeout=3.0):
                cancel_observed.set()
            return SubmissionPayload(body={"evidence_payload": {}})

        worker = LeaseWorker(client, _worker_config(renew_interval_sec=0.03), handler)
        result = worker.process_work_item(work_item)

        assert cancel_observed.is_set()
        assert result.status is WorkerTickStatus.CANCELLED
        assert isinstance(result.error, LeaseExpiredError)
        assert len(mock_server.submissions) == 0

    def test_transitive_ancestor_rollback_cancels_descendant_and_fresh_claim_succeeds(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        """Item 15: ancestor rollback invalidates descendant work lease permanently.

        Even if the ancestor is restored via Redo before the worker's next
        heartbeat, the invalidated `EVIDENCE_RUN` lease is never resurrected
        (`409 STAGE_INVALIDATED` -> immediate cancellation), any descendant
        `DISPUTE_REVIEW` lease stays intact, and a fresh claim succeeds on the
        next tick.
        """
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-lineage",
                runner_type="avgrs.official/test-v1",
                node_id="node-descendant-c",
                pinned_tx_id="tx-c-ver",
                lease_id="lease-desc-1",
                claim_token="tok-desc-1",
            )
        )
        # Descendant DISPUTE_REVIEW lease must remain intact across ancestor rollback
        dispute_work_item = make_work_item(
            lease_id="lease-desc-dispute",
            claim_token="tok-desc-dispute",
            work_kind=WorkKind.DISPUTE_REVIEW,
            direction_id="dir-lineage",
            node_id="node-descendant-c",
            pinned_tx_id="tx-c-ver",
            dispute_id="disp-c-1",
        )
        mock_server.seed_active_lease(dispute_work_item)

        cancel_observed = threading.Event()
        handled_leases: list[str] = []

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            handled_leases.append(item.lease_id)
            if item.lease_id == "lease-desc-1":
                assert mock_server.wait_for_renew(item.lease_id, count=1, timeout=3.0)
                # Ancestor A rollback transitively taints descendant C
                invalidated = mock_server.invalidate_stage_leases_for_nodes(
                    ["node-descendant-c"]
                )
                assert invalidated == ["lease-desc-1"]
                # Ancestor A Redo restores fresh-claim eligibility without
                # resurrecting lease-desc-1
                mock_server.seed_lease_job(
                    SeededLeaseJob(
                        work_kind=WorkKind.EVIDENCE_RUN,
                        direction_id="dir-lineage",
                        runner_type="avgrs.official/test-v1",
                        node_id="node-descendant-c",
                        pinned_tx_id="tx-c-ver",
                        lease_id="lease-desc-2",
                        claim_token="tok-desc-2",
                    )
                )
                if cancel.wait(timeout=3.0):
                    cancel_observed.set()
            return SubmissionPayload(
                body={"evidence_payload": {"status": "COMPLETED", "score": 0.9}},
                idempotency_key=f"idem-{item.lease_id}",
            )

        worker = LeaseWorker(client, _worker_config(renew_interval_sec=0.03), handler)

        # Tick 1: in-flight lease-desc-1 is cancelled on 409 STAGE_INVALIDATED
        tick1 = worker.run_once()
        assert cancel_observed.is_set()
        assert tick1.status is WorkerTickStatus.CANCELLED
        assert tick1.lease_id == "lease-desc-1"
        assert isinstance(tick1.error, StageInvalidatedError)
        assert tick1.submit_result is None
        assert (
            len(
                mock_server.requests_for(
                    "POST", f"{API_PREFIX}/leases/lease-desc-1/submit"
                )
            )
            == 0
        )
        assert (
            len(
                mock_server.requests_for(
                    "POST", f"{API_PREFIX}/leases/lease-desc-1/release"
                )
            )
            == 0
        )

        # Descendant DISPUTE_REVIEW lease remained intact and renewable
        renewed_disp = client.renew_lease(
            "lease-desc-dispute", claim_token="tok-desc-dispute"
        )
        assert renewed_disp.lease_id == "lease-desc-dispute"

        # Tick 2: fresh claim on restored descendant C succeeds and submits
        tick2 = worker.run_once()
        assert tick2.status is WorkerTickStatus.SUBMITTED
        assert tick2.lease_id == "lease-desc-2"
        assert tick2.submit_result is not None
        assert tick2.submit_result.effective_stage is NodeStage.EVIDENCED
        assert handled_leases == ["lease-desc-1", "lease-desc-2"]


class TestLeaseWorkerFailureBoundary:
    def test_graceful_release_with_explicit_backoff_on_runner_infra_error(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                runner_type="avgrs.official/test-v1",
                node_id="node-infra",
                pinned_tx_id="tx-infra",
                lease_id="lease-infra",
                claim_token="tok-infra",
            )
        )

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            raise RunnerInfraError(
                "Docker daemon unreachable",
                retry_after_sec=45.0,
            )

        worker = LeaseWorker(
            client, _worker_config(infra_retry_after_sec=20.0), handler
        )
        result = worker.run_once()

        assert result.status is WorkerTickStatus.RELEASED
        assert result.lease_id == "lease-infra"
        assert result.release_result is not None
        assert result.release_result.released is True
        assert isinstance(result.error, RunnerInfraError)
        assert len(mock_server.submissions) == 0
        assert len(mock_server.releases) == 1
        assert mock_server.releases[0]["reason"] == "Docker daemon unreachable"
        assert mock_server.releases[0]["retry_after_sec"] == 45.0

    def test_release_falls_back_to_config_infra_retry_after_sec(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        work_item = make_work_item(
            lease_id="lease-infra-fallback",
            claim_token="tok-infra-fb",
            node_id="node-infra-fb",
        )
        mock_server.seed_active_lease(work_item)

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            raise RunnerInfraError("Host GPU OOM")

        worker = LeaseWorker(
            client, _worker_config(infra_retry_after_sec=25.0), handler
        )
        result = worker.process_work_item(work_item)

        assert result.status is WorkerTickStatus.RELEASED
        assert len(mock_server.releases) == 1
        assert mock_server.releases[0]["retry_after_sec"] == 25.0

    def test_candidate_execution_failure_submits_empirical_evidence_not_release(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                runner_type="avgrs.official/test-v1",
                node_id="node-cand-fail",
                pinned_tx_id="tx-cand-fail",
                lease_id="lease-cand-fail",
                claim_token="tok-cand-fail",
            )
        )
        err_artifact = ArtifactRef(
            slot="telemetry_json",
            sha256="d" * 64,
            media_type="application/json",
            size_bytes=128,
        )

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            raise CandidateExecutionFailure(
                reason_code="CANDIDATE_SYNTAX_ERROR",
                evidence_payload={
                    "status": "FAILED",
                    "error": "SyntaxError at line 3",
                },
                output_artifacts=(err_artifact,),
                receipt={"exit_code": 1},
            )

        worker = LeaseWorker(client, _worker_config(), handler)
        result = worker.run_once()

        assert result.status is WorkerTickStatus.SUBMITTED
        assert result.lease_id == "lease-cand-fail"
        assert result.submit_result is not None
        assert len(mock_server.releases) == 0
        assert len(mock_server.submissions) == 1

        submitted = mock_server.submissions[0]
        assert submitted["idempotency_key"]
        body = submitted["body"]
        assert isinstance(body, dict)
        assert body["claim_token"] == "tok-cand-fail"
        assert body["evidence_payload"] == {
            "status": "FAILED",
            "error": "SyntaxError at line 3",
        }
        assert body["output_artifacts"] == [
            {
                "slot": "telemetry_json",
                "sha256": "d" * 64,
                "media_type": "application/json",
                "size_bytes": 128,
            }
        ]
        assert body["receipt"] == {"exit_code": 1}


class TestLeaseWorkerRunForeverAndShutdown:
    def test_run_forever_respects_max_iterations(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-1",
                runner_type="avgrs.official/test-v1",
                node_id="node-loop-1",
                pinned_tx_id="tx-loop-1",
                lease_id="lease-loop-1",
                claim_token="tok-loop-1",
            )
        )

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            return SubmissionPayload(body={"evidence_payload": {"ok": True}})

        worker = LeaseWorker(client, _worker_config(poll_interval_sec=0.01), handler)
        results = worker.run_forever(max_iterations=3)

        assert isinstance(results, tuple)
        assert len(results) == 3
        assert results[0].status is WorkerTickStatus.SUBMITTED
        assert results[1].status is WorkerTickStatus.IDLE
        assert results[2].status is WorkerTickStatus.IDLE

    def test_run_forever_clean_shutdown_wakes_immediately_on_stop(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            return SubmissionPayload(body={"evidence_payload": {}})

        worker = LeaseWorker(client, _worker_config(poll_interval_sec=10.0), handler)
        results_holder: list[tuple[WorkerTickResult, ...]] = []
        exc_holder: list[BaseException] = []

        def target() -> None:
            try:
                results_holder.append(worker.run_forever())
            except BaseException as exc:  # noqa: BLE001
                exc_holder.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()

        # Wait briefly so the worker enters its idle poll sleep (or fails fast in M3-T)
        time.sleep(0.08)
        t0 = time.monotonic()
        worker.stop()
        thread.join(timeout=2.0)
        elapsed = time.monotonic() - t0

        if exc_holder:
            raise exc_holder[0]

        assert not thread.is_alive()
        assert worker.is_stopped is True
        # Must wake immediately on stop(), not sleep through poll_interval_sec=10.0
        assert elapsed < 2.0
        assert len(results_holder) == 1

    def test_m2_heartbeat_clamps_below_granted_lease_ttl(
        self, mock_server: MockAvgrsServer, client: AvgrsClient
    ):
        """M2: Heartbeat interval must clamp below granted lease_until - now."""
        mock_server.set_now(time.time())
        mock_server.seed_lease_job(
            SeededLeaseJob(
                work_kind=WorkKind.EVIDENCE_RUN,
                direction_id="dir-short-lease",
                runner_type="avgrs.official/test-v1",
                node_id="node-short-lease",
                pinned_tx_id="tx-short-lease",
                lease_id="lease-short-hb",
                claim_token="tok-short-hb",
                granted_ttl_sec=0.30,
            )
        )
        saw_renew = False

        def handler(item: WorkItem, cancel: threading.Event) -> SubmissionPayload:
            nonlocal saw_renew
            # Worker is configured with a 60s heartbeat, but server granted 0.30s!
            # A clamped heartbeat (~0.10-0.15s) MUST fire well within 0.45s.
            saw_renew = mock_server.wait_for_renew(item.lease_id, count=1, timeout=0.45)
            return SubmissionPayload(
                body={"evidence_payload": {"status": "COMPLETED"}},
                idempotency_key="idem-short-hb",
            )

        worker = LeaseWorker(
            client,
            _worker_config(renew_interval_sec=60.0),
            handler,
        )
        result = worker.run_once()
        assert result.status is WorkerTickStatus.SUBMITTED
        assert saw_renew is True
        assert mock_server.renew_count("lease-short-hb") >= 1
