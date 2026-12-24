"""Focused regression tests for Invariant 6 (Claim/Submit Actor Eligibility Parity)."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from avgrs.client.errors import RunnerInfraError
from avgrs.client.http_client import LeaseHandle, WorkItem
from avgrs.client.starter_runner import StarterAcceptanceVerifier, StarterVerifierConfig
from avgrs.core.types import GateType, LineageKind
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import AuditVerdict, DisputeVerdict, WorkKind
from avgrs.service import (
    Actor,
    ActorRole,
    AuthAction,
    AvgrsService,
    BearerTokenAuthPolicy,
    EarliestDeadlineLeaseScheduler,
    GateRegistry,
    LocalFsBlobStore,
    NoopEventSink,
    QuorumEvidenceGate,
    ReviewerLeaseAcceptanceGate,
    ServiceError,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    StageAttestation,
    lease_actor_eligibility_error,
)
from avgrs.service import TestClock as DeterministicClock
from avgrs.service.adapters import _dump


class _MutableAuthPolicy:
    """Bearer-like AuthPolicy supporting live role revocation during tests."""

    def __init__(self, actors: dict[str, Actor]) -> None:
        self.actors = dict(actors)
        self._inner = BearerTokenAuthPolicy(tokens={})

    def authenticate(self, authorization_header: str | None) -> Actor:
        raise NotImplementedError

    def authorize(
        self,
        actor: Actor,
        action: AuthAction,
        *,
        direction=None,
        work_kind: WorkKind | None = None,
        now: float | None = None,
    ) -> None:
        current = self.actors.get(actor.actor_id, actor)
        self._inner.authorize(
            current, action, direction=direction, work_kind=work_kind, now=now
        )


def _direction_payload(
    direction_id: str,
    *,
    allow_self_attestation: bool = False,
    metadata: dict | None = None,
) -> dict:
    payload: dict = {
        "direction_id": direction_id,
        "title": f"Direction {direction_id}",
        "hypothesis_schema": {
            "type": "object",
            "required": ["claim"],
            "properties": {"claim": {"type": "string"}},
        },
        "verification_rubric": "Verify claim.",
        "execution_profile": {
            "runner_type": "test/parity-v1",
            "input_slots": [],
            "evidence_schema": {
                "type": "object",
                "required": ["score"],
                "properties": {"score": {"type": "number"}},
            },
            "output_slots": [],
        },
        "acceptance_criteria": {"mode": "REVIEWER_LEASE"},
        "stage_ttls": {
            "proposal_sec": 600.0,
            "verified_sec": 600.0,
            "evidenced_sec": 600.0,
        },
        "allow_self_attestation": allow_self_attestation,
        "max_concurrent_leases": 2,
    }
    if metadata is not None:
        payload["metadata"] = metadata
    return payload


def _make_service(
    tmp_path: Path, actors: dict[str, Actor]
) -> tuple[AvgrsService, SqliteStateStore, _MutableAuthPolicy]:
    store = SqliteStateStore(str(tmp_path / "parity.sqlite3"))
    clock = DeterministicClock(state_store=store)
    auth = _MutableAuthPolicy(actors)
    service = AvgrsService(
        state_store=store,
        blob_store=LocalFsBlobStore(str(tmp_path / "blobs"), clock=clock),
        auth_policy=auth,
        gates=GateRegistry(
            SingleAuditorSemanticGate(),
            QuorumEvidenceGate(),
            ReviewerLeaseAcceptanceGate(),
            SingleArbiterDisputeGate(),
        ),
        clock=clock,
        lease_scheduler=EarliestDeadlineLeaseScheduler(),
        event_sink=NoopEventSink(),
    )
    return service, store, auth


def _advance_to_evidenced(
    service: AvgrsService,
    direction_id: str,
    proposer: Actor,
    worker: Actor,
) -> tuple[str, str]:
    node = service.create_node(
        proposer,
        direction_id,
        lineage_kind=LineageKind.NOVEL,
        parents=(),
        payload={"claim": "test"},
    )
    sem = service.claim_lease(
        worker, work_kind=WorkKind.SEMANTIC_AUDIT, worker_id="w-sem"
    )
    assert sem is not None
    service.submit_lease(
        worker,
        sem.lease.lease_id,
        claim_token=sem.lease.claim_token,
        idempotency_key=f"sem-{node.projected.node_id}",
        payload={"verdict": AuditVerdict.PASS, "rubric_receipt": {"ok": True}},
    )
    ev = service.claim_lease(worker, work_kind=WorkKind.EVIDENCE_RUN, worker_id="w-ev")
    assert ev is not None
    res = service.submit_lease(
        worker,
        ev.lease.lease_id,
        claim_token=ev.lease.claim_token,
        idempotency_key=f"ev-{node.projected.node_id}",
        payload={"evidence_payload": {"score": 0.9}, "receipt": {"ok": True}},
    )
    return node.projected.node_id, res.tx_ids[0]


def test_acceptance_review_claim_excludes_evidence_contributor(tmp_path: Path) -> None:
    admin = Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN}))
    workers = frozenset(
        {
            ActorRole.CONTRIBUTOR,
            ActorRole.AUDITOR,
            ActorRole.EVIDENCER,
            ActorRole.REVIEWER,
        }
    )
    worker1 = Actor("worker-1", workers)
    worker2 = Actor("worker-2", workers)
    service, _, _ = _make_service(
        tmp_path, {"admin": admin, "worker-1": worker1, "worker-2": worker2}
    )
    service.create_direction(admin, _direction_payload("dir-strict"))
    service.approve_direction(admin, "dir-strict")
    _advance_to_evidenced(service, "dir-strict", worker1, worker1)

    # Evidence contributor MUST NOT receive an ACCEPTANCE_REVIEW lease (204).
    assert (
        service.claim_lease(
            worker1,
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            direction_ids=["dir-strict"],
            worker_id="w-acc-1",
        )
        is None
    )

    # Independent reviewer CAN claim and finalize it.
    acc = service.claim_lease(
        worker2,
        work_kind=WorkKind.ACCEPTANCE_REVIEW,
        direction_ids=["dir-strict"],
        worker_id="w-acc-2",
    )
    assert acc is not None
    submitted = service.submit_lease(
        worker2,
        acc.lease.lease_id,
        claim_token=acc.lease.claim_token,
        idempotency_key="acc-ok",
        payload={"verdict": AuditVerdict.PASS, "review_receipt": {"ok": True}},
    )
    assert submitted.effective_stage == "ACCEPTED"

    # When allow_self_attestation=True, the evidence contributor CAN claim & submit.
    service.create_direction(
        admin, _direction_payload("dir-dev", allow_self_attestation=True)
    )
    service.approve_direction(admin, "dir-dev")
    _advance_to_evidenced(service, "dir-dev", worker1, worker1)
    self_acc = service.claim_lease(
        worker1,
        work_kind=WorkKind.ACCEPTANCE_REVIEW,
        direction_ids=["dir-dev"],
        worker_id="w-self-acc",
    )
    assert self_acc is not None
    self_res = service.submit_lease(
        worker1,
        self_acc.lease.lease_id,
        claim_token=self_acc.lease.claim_token,
        idempotency_key="acc-self-ok",
        payload={"verdict": AuditVerdict.PASS, "review_receipt": {"ok": True}},
    )
    assert self_res.effective_stage == "ACCEPTED"


def test_revoked_actor_cannot_renew_or_submit_but_can_release(tmp_path: Path) -> None:
    admin = Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN}))
    auditor = Actor("auditor", frozenset({ActorRole.CONTRIBUTOR, ActorRole.AUDITOR}))
    service, _, auth = _make_service(tmp_path, {"admin": admin, "auditor": auditor})
    service.create_direction(admin, _direction_payload("dir-1"))
    service.approve_direction(admin, "dir-1")
    service.create_node(
        admin,
        "dir-1",
        lineage_kind=LineageKind.NOVEL,
        parents=(),
        payload={"claim": "revoke-test"},
    )
    claimed = service.claim_lease(
        auditor,
        work_kind=WorkKind.SEMANTIC_AUDIT,
        direction_ids=["dir-1"],
        worker_id="w-aud",
    )
    assert claimed is not None

    # Revoke AUDITOR role after claim.
    auth.actors["auditor"] = Actor("auditor", frozenset({ActorRole.CONTRIBUTOR}))

    with pytest.raises(ServiceError) as renew_exc:
        service.renew_lease(
            auditor,
            claimed.lease.lease_id,
            claim_token=claimed.lease.claim_token,
        )
    assert renew_exc.value.code is ApiErrorCode.FORBIDDEN

    with pytest.raises(ServiceError) as submit_exc:
        service.submit_lease(
            auditor,
            claimed.lease.lease_id,
            claim_token=claimed.lease.claim_token,
            idempotency_key="revoked-sub",
            payload={"verdict": AuditVerdict.PASS, "rubric_receipt": {"ok": True}},
        )
    assert submit_exc.value.code is ApiErrorCode.FORBIDDEN

    # Release remains allowed so revoked workers never strand lease slots.
    released = service.release_lease(
        auditor,
        claimed.lease.lease_id,
        claim_token=claimed.lease.claim_token,
        reason="role_revoked",
    )
    assert released.released is True


def test_direction_scoped_admin_claim_and_me_parity(tmp_path: Path) -> None:
    sys_admin = Actor("sys", frozenset({ActorRole.SYSTEM_ADMIN}))
    dir_admin = Actor(
        "d1-admin",
        frozenset({ActorRole.CONTRIBUTOR}),
        admin_direction_ids=frozenset({"dir-1"}),
    )
    proposer = Actor("prop", frozenset({ActorRole.CONTRIBUTOR}))
    service, _, _ = _make_service(
        tmp_path,
        {"sys": sys_admin, "d1-admin": dir_admin, "prop": proposer},
    )
    # Untrusted metadata.admin_actor_ids must NOT grant admin authority or /me entry.
    service.create_direction(
        proposer,
        _direction_payload("dir-1", metadata={"admin_actor_ids": ["prop"]}),
    )
    service.create_direction(sys_admin, _direction_payload("dir-2"))
    service.approve_direction(sys_admin, "dir-1")
    service.approve_direction(sys_admin, "dir-2")

    assert service.get_me(proposer).admin_direction_ids == ()
    assert service.get_me(dir_admin).admin_direction_ids == ("dir-1",)

    n1 = service.create_node(
        proposer,
        "dir-1",
        lineage_kind=LineageKind.NOVEL,
        parents=(),
        payload={"claim": "d1"},
    )
    n2 = service.create_node(
        proposer,
        "dir-2",
        lineage_kind=LineageKind.NOVEL,
        parents=(),
        payload={"claim": "d2"},
    )
    sem1 = service.claim_lease(
        dir_admin,
        work_kind=WorkKind.SEMANTIC_AUDIT,
        direction_ids=["dir-1"],
        worker_id="w-d1-sem",
    )
    assert sem1 is not None and sem1.node.projected.node_id == n1.projected.node_id
    ver1 = service.submit_lease(
        dir_admin,
        sem1.lease.lease_id,
        claim_token=sem1.lease.claim_token,
        idempotency_key="d1-sem",
        payload={"verdict": AuditVerdict.PASS, "rubric_receipt": {"ok": True}},
    )
    service.open_dispute(
        proposer,
        n1.projected.node_id,
        target_tx_id=ver1.tx_ids[0],
        reason_code="CHECK",
        rationale="Check direction admin arbitration.",
    )
    # Unscoped claim narrows strictly to dir-1; explicit dir-2 claim is FORBIDDEN.
    disp_claim = service.claim_lease(
        dir_admin, work_kind=WorkKind.DISPUTE_REVIEW, worker_id="w-d1-disp"
    )
    assert disp_claim is not None
    assert disp_claim.lease.direction_id == "dir-1"
    resolved = service.submit_lease(
        dir_admin,
        disp_claim.lease.lease_id,
        claim_token=disp_claim.lease.claim_token,
        idempotency_key="d1-disp",
        payload={
            "verdict": DisputeVerdict.DISMISS,
            "dismissal_kind": "GOOD_FAITH",
            "reason_code": "OK",
            "adjudication_receipt": {"ok": True},
        },
    )
    assert resolved.dispute_status == "DISMISSED"

    with pytest.raises(ServiceError) as exc:
        service.claim_lease(
            dir_admin,
            work_kind=WorkKind.SEMANTIC_AUDIT,
            direction_ids=["dir-2"],
            worker_id="w-d2-denied",
        )
    assert exc.value.code is ApiErrorCode.FORBIDDEN
    assert n2.projected.direction_id == "dir-2"

    # Mixed explicit direction_ids fails closed.
    with pytest.raises(ServiceError) as mixed_exc:
        service.claim_lease(
            dir_admin,
            work_kind=WorkKind.SEMANTIC_AUDIT,
            direction_ids=["dir-1", "dir-2"],
            worker_id="w-mixed-denied",
        )
    assert mixed_exc.value.code is ApiErrorCode.FORBIDDEN


def test_non_evidence_pending_attestation_does_not_exclude_evidencer(
    tmp_path: Path,
) -> None:
    admin = Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN}))
    ev = Actor("ev-1", frozenset({ActorRole.CONTRIBUTOR, ActorRole.EVIDENCER}))
    service, store, _ = _make_service(tmp_path, {"admin": admin, "ev-1": ev})
    d = service.create_direction(admin, _direction_payload("dir-q"))
    service.approve_direction(admin, "dir-q")
    service.create_node(
        admin,
        "dir-q",
        lineage_kind=LineageKind.NOVEL,
        parents=(),
        payload={"claim": "quorum-gate-filter"},
    )
    sem = service.claim_lease(
        admin, work_kind=WorkKind.SEMANTIC_AUDIT, worker_id="w-sem"
    )
    assert sem is not None
    ver = service.submit_lease(
        admin,
        sem.lease.lease_id,
        claim_token=sem.lease.claim_token,
        idempotency_key="sem-q",
        payload={"verdict": AuditVerdict.PASS, "rubric_receipt": {"ok": True}},
    )
    nid = sem.node.projected.node_id
    non_ev_att = StageAttestation(
        attestation_id="att-sem-pending",
        node_id=nid,
        direction_id="dir-q",
        pinned_tx_id=ver.tx_ids[0],
        gate=GateType.SEMANTIC,
        actor_id="ev-1",
        lease_id="lease-sem-pending",
        submitted_at=1.0,
        payload={},
        attempt_epoch=1,
    )
    # Insert a hypothetical pending non-EVIDENCE row in the same epoch.
    with store.transaction():
        store._db.execute(
            "INSERT INTO stage_attestations VALUES(?,?,?,?,?)",
            (
                non_ev_att.attestation_id,
                nid,
                1,
                None,
                _dump(non_ev_att),
            ),
        )
    assert (
        lease_actor_eligibility_error(
            work_kind=WorkKind.EVIDENCE_RUN,
            actor_id="ev-1",
            direction=d,
            prior_attestations=(non_ev_att,),
            attempt_epoch=1,
            pinned_tx_id=ver.tx_ids[0],
        )
        is None
    )
    claimed = service.claim_lease(
        ev,
        work_kind=WorkKind.EVIDENCE_RUN,
        direction_ids=["dir-q"],
        worker_id="w-ev-q",
    )
    assert claimed is not None
    res = service.submit_lease(
        ev,
        claimed.lease.lease_id,
        claim_token=claimed.lease.claim_token,
        idempotency_key="ev-q",
        payload={"evidence_payload": {"score": 0.5}, "receipt": {"ok": True}},
    )
    assert res.effective_stage == "EVIDENCED"


def test_starter_verifier_handle_work_item_releases_on_self_attestation() -> None:
    verifier = StarterAcceptanceVerifier(
        MagicMock(),
        StarterVerifierConfig(
            worker_id="starter-self",
            actor_id="ev-actor",
            allow_self_attestation=False,
        ),
    )
    item = WorkItem(
        lease=LeaseHandle(
            lease_id="l1",
            claim_token="tok1",
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            direction_id="d1",
            node_id="n1",
            pinned_tx_id="tx1",
            lease_until=9999.0,
        ),
        node={
            "evidence_attestations": [{"attestation_id": "a1", "actor_id": "ev-actor"}]
        },
    )
    with pytest.raises(RunnerInfraError, match="SELF_ATTESTATION_FORBIDDEN"):
        verifier.handle_work_item(item, threading.Event())
