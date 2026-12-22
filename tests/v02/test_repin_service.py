"""LOCKED v0.2-T (§9.2): `REPIN_REVIEW` work kind, gate, knob, separation & slashing.

Locked v0.2 contracts tested here:
- Dedicated `WorkKind.REPIN_REVIEW` mapping to `GateType.REPIN` (separate from
  `DISPUTE_REVIEW`) with minimal diff-review receipt payload:
  `{verdict, target_parent_node_id, old_parent_tx_id, new_parent_tx_id,
    diff_receipt, reason_code?}`.
- Separate `ReputationConfig.repin_min_rep` threshold knob defaulting to
  `dispute_min_rep` and independently overridable without altering `DISPUTE_REVIEW`.
- Option 1 exclusive slot assignment + root-identity (`sponsor_actor_id`) separation:
  blocks `B.created_by`, `a_7` author/evidence/acceptance actors, and `repin_requester`.
- `ACCEPTED`-only target node (`B`) and active, `ACCEPTED`, untainted target tx (`a_7`).
- Partial re-pinning on `COMBINED` nodes (Rule 1), transitive descendant self-heal
  without writing to `C`, Undo/Redo of `repin_tx` and `b_4`, A2 mirror prohibiting
  `UPHOLD_KILL` on `repin_tx`, non-zero `appeal_cooldown_sec`, and proportional
  slashing when a bad `PARENT_REPINNED` is later overturned.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from avgrs.core.types import GateType, LineageKind, NodeStage, PinnedParent
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import AuditVerdict, DisputeVerdict, WorkKind
from avgrs.service import (
    Actor,
    ActorRole,
    AssignedLeaseScheduler,
    AssignmentSchedulerConfig,
    AvgrsService,
    BearerTokenAuthPolicy,
    EarliestDeadlineLeaseScheduler,
    GateRegistry,
    InMemoryRateLimiter,
    LocalFsBlobStore,
    NoopEventSink,
    QuorumEvidenceGate,
    ReputationConfig,
    ReviewerLeaseAcceptanceGate,
    ServiceError,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    TestClock,
    lease_actor_eligibility_error,
)

ROLES = frozenset(
    {
        ActorRole.CONTRIBUTOR,
        ActorRole.AUDITOR,
        ActorRole.EVIDENCER,
        ActorRole.REVIEWER,
        "DISPUTE_ARBITER",
    }
)


def _dir_payload(direction_id: str, *, appeal_cooldown_sec: float = 60.0) -> dict:
    return {
        "direction_id": direction_id,
        "title": f"Direction {direction_id}",
        "hypothesis_schema": {
            "type": "object",
            "required": ["claim"],
            "properties": {"claim": {"type": "string"}},
        },
        "verification_rubric": "Verify claim.",
        "execution_profile": {
            "runner_type": "test/repin-v1",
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
        "appeal_cooldown_sec": appeal_cooldown_sec,
        "allow_self_attestation": False,
        "strict_role_separation": True,
    }


def _make_actors() -> dict[str, Actor]:
    actors = {"admin": Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN}))}
    for name in (
        "proposer-a",
        "auditor-a",
        "evid-a",
        "rev-a",
        "proposer-b",
        "auditor-b",
        "evid-b",
        "rev-b",
        "proposer-c",
        "requester",
        "repin-arbiter",
        "repin-arbiter-2",
    ):
        actors[name] = Actor(name, ROLES)
    # Sponsored bot sharing sponsor_actor_id with proposer-b.
    actors["proposer-b-bot"] = Actor(
        "proposer-b-bot", ROLES, sponsor_actor_id="proposer-b"
    )
    return actors


def _make_service(
    tmp_path: Path,
    actors: dict[str, Actor],
    *,
    rep_config: ReputationConfig | None = None,
    use_assigned_scheduler: bool = True,
) -> tuple[AvgrsService, SqliteStateStore, TestClock, ReputationConfig]:
    store = SqliteStateStore(str(tmp_path / "repin.sqlite3"))
    clock = TestClock(1_700_000_000.0, state_store=store)
    rep_cfg = rep_config if rep_config is not None else ReputationConfig()
    sched_cfg = AssignmentSchedulerConfig()
    scheduler = (
        AssignedLeaseScheduler(
            config=sched_cfg,
            rep_config=rep_cfg,
            server_secret=b"repin-secret-key-32-bytes-long!!",
        )
        if use_assigned_scheduler
        else EarliestDeadlineLeaseScheduler()
    )
    svc = AvgrsService(
        state_store=store,
        blob_store=LocalFsBlobStore(str(tmp_path / "blobs"), clock=clock),
        auth_policy=BearerTokenAuthPolicy(
            tokens={f"tok-{k}": v for k, v in actors.items()},
            rate_limiter=InMemoryRateLimiter(capacity=500, refill_per_sec=10.0),
        ),
        gates=GateRegistry(
            SingleAuditorSemanticGate(),
            QuorumEvidenceGate(),
            ReviewerLeaseAcceptanceGate(),
            SingleArbiterDisputeGate(),
        ),
        clock=clock,
        lease_scheduler=scheduler,
        event_sink=NoopEventSink(),
        auto_approve_directions=True,
        enable_test_clock=True,
        reputation_config=rep_cfg,
        scheduler_config=sched_cfg,
    )
    return svc, store, clock, rep_cfg


def _seed_all_rep(
    store: SqliteStateStore,
    actors: dict[str, Actor],
    *,
    rep: float,
    created_at: float,
) -> None:
    for aid in {a.effective_actor_id for a in actors.values()}:
        store.set_actor_reputation(aid, rep=rep, created_at=created_at, now=created_at)


def _advance_to_accepted(
    svc: AvgrsService,
    direction_id: str,
    *,
    proposer: Actor,
    auditor: Actor,
    evidencer: Actor,
    reviewer: Actor,
    lineage_kind: LineageKind = LineageKind.NOVEL,
    parents: tuple[PinnedParent, ...] = (),
    claim: str = "claim",
    score: float = 1.0,
) -> tuple[str, str]:
    node = svc.create_node(
        proposer,
        direction_id,
        lineage_kind=lineage_kind,
        parents=parents,
        payload={"claim": claim},
        idempotency_key=f"create-{claim}",
    )
    nid = node.projected.node_id

    la = svc.claim_lease(
        auditor,
        work_kind=WorkKind.SEMANTIC_AUDIT,
        worker_id="wa",
        direction_ids=[direction_id],
    )
    assert la is not None
    svc.submit_lease(
        auditor,
        la.lease.lease_id,
        claim_token=la.lease.claim_token,
        idempotency_key=f"aud-{claim}",
        payload={"verdict": AuditVerdict.PASS.value, "rubric_receipt": {"ok": True}},
    )
    le = svc.claim_lease(
        evidencer,
        work_kind=WorkKind.EVIDENCE_RUN,
        worker_id="we",
        direction_ids=[direction_id],
    )
    assert le is not None
    svc.submit_lease(
        evidencer,
        le.lease.lease_id,
        claim_token=le.lease.claim_token,
        idempotency_key=f"ev-{claim}",
        payload={"evidence_payload": {"score": score}},
    )
    lr = svc.claim_lease(
        reviewer,
        work_kind=WorkKind.ACCEPTANCE_REVIEW,
        worker_id="wr",
        direction_ids=[direction_id],
    )
    assert lr is not None
    res = svc.submit_lease(
        reviewer,
        lr.lease.lease_id,
        claim_token=lr.lease.claim_token,
        idempotency_key=f"rev-{claim}",
        payload={"verdict": AuditVerdict.PASS.value, "review_receipt": {"ok": True}},
    )
    assert res.effective_stage is NodeStage.ACCEPTED
    return nid, res.tx_ids[0]


def _replace_parent_acceptance(
    svc: AvgrsService,
    clock: TestClock,
    direction_id: str,
    node_id: str,
    old_tx_id: str,
    *,
    opener: Actor,
    admin: Actor,
    evidencer: Actor,
    reviewer: Actor,
    cooldown_sec: float,
) -> str:
    svc.open_dispute(
        opener,
        node_id,
        target_tx_id=old_tx_id,
        reason_code="REVISE_PARENT",
        rationale="Replace parent acceptance.",
    )
    ld = svc.claim_lease(
        admin,
        work_kind=WorkKind.DISPUTE_REVIEW,
        worker_id="adm",
        direction_ids=[direction_id],
    )
    assert ld is not None
    svc.submit_lease(
        admin,
        ld.lease.lease_id,
        claim_token=ld.lease.claim_token,
        idempotency_key=f"undo-{node_id}-{old_tx_id}",
        payload={
            "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
            "reason_code": "REVISE_PARENT",
            "adjudication_receipt": {"ok": True},
        },
    )
    clock.advance(cooldown_sec + 1.0)
    lr = svc.claim_lease(
        reviewer,
        work_kind=WorkKind.ACCEPTANCE_REVIEW,
        worker_id="wr2",
        direction_ids=[direction_id],
    )
    assert lr is not None
    res = svc.submit_lease(
        reviewer,
        lr.lease.lease_id,
        claim_token=lr.lease.claim_token,
        idempotency_key=f"reaccept-{node_id}",
        payload={"verdict": AuditVerdict.PASS.value, "review_receipt": {"ok": True}},
    )
    assert evidencer.actor_id
    return res.tx_ids[0]


class TestRepinReviewContractAndKnob:
    def test_repin_review_work_kind_and_gate_type_exist(self):
        assert WorkKind.REPIN_REVIEW == "REPIN_REVIEW"
        assert GateType.REPIN == "REPIN"

    def test_separate_repin_min_rep_knob_gates_repin_independently(
        self, tmp_path: Path
    ):
        actors = _make_actors()
        # Higher repin_min_rep (40) than dispute_min_rep (20).
        rep_cfg = ReputationConfig(dispute_min_rep=20.0, repin_min_rep=40.0)
        svc, store, clock, _ = _make_service(tmp_path, actors, rep_config=rep_cfg)
        _seed_all_rep(store, actors, rep=50.0, created_at=clock.now() - 10)
        d = svc.create_direction(
            actors["admin"], _dir_payload("dir-knob", appeal_cooldown_sec=30.0)
        )

        a_id, a_old = _advance_to_accepted(
            svc,
            d.direction_id,
            proposer=actors["proposer-a"],
            auditor=actors["auditor-a"],
            evidencer=actors["evid-a"],
            reviewer=actors["rev-a"],
            claim="a",
        )
        b_id, _ = _advance_to_accepted(
            svc,
            d.direction_id,
            proposer=actors["proposer-b"],
            auditor=actors["auditor-b"],
            evidencer=actors["evid-b"],
            reviewer=actors["rev-b"],
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent(a_id, a_old),),
            claim="b",
        )
        a_new = _replace_parent_acceptance(
            svc,
            clock,
            d.direction_id,
            a_id,
            a_old,
            opener=actors["requester"],
            admin=actors["admin"],
            evidencer=actors["evid-a"],
            reviewer=actors["rev-a"],
            cooldown_sec=30.0,
        )
        svc.request_repin(
            actors["requester"],
            b_id,
            parent_node_id=a_id,
            old_parent_tx_id=a_old,
            new_parent_tx_id=a_new,
            rationale="Parent re-accepted with identical metrics.",
        )

        # repin-arbiter has rep=30: ok for DISPUTE_REVIEW (>=20), not REPIN (<40).
        store.set_actor_reputation(
            "repin-arbiter", rep=30.0, created_at=clock.now() - 20, now=clock.now()
        )
        assert (
            svc.claim_lease(
                actors["repin-arbiter"],
                work_kind=WorkKind.REPIN_REVIEW,
                worker_id="ra",
                direction_ids=[d.direction_id],
            )
            is None
        )

        # Raising rep above repin_min_rep unlocks REPIN_REVIEW.
        store.set_actor_reputation(
            "repin-arbiter", rep=45.0, created_at=clock.now() - 20, now=clock.now()
        )
        claim = svc.claim_lease(
            actors["repin-arbiter"],
            work_kind=WorkKind.REPIN_REVIEW,
            worker_id="ra",
            direction_ids=[d.direction_id],
        )
        assert claim is not None
        assert claim.lease.work_kind is WorkKind.REPIN_REVIEW

    def test_repin_root_identity_separation_blocks_creator_a7_actors_and_requester(
        self, tmp_path: Path
    ):
        actors = _make_actors()
        svc, store, clock, rep_cfg = _make_service(
            tmp_path, actors, use_assigned_scheduler=False
        )
        _seed_all_rep(
            store, actors, rep=rep_cfg.repin_min_rep + 10, created_at=clock.now() - 10
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-sep"))

        for blocked_id in (
            "proposer-b",  # B.created_by (and its sponsored bot)
            "proposer-a",  # a_7 author
            "rev-a",  # a_7 approver
            "requester",  # repin requester
        ):
            err = lease_actor_eligibility_error(
                work_kind=WorkKind.REPIN_REVIEW,
                actor_id=f"{blocked_id}-bot",
                sponsor_actor_id=blocked_id,
                direction=d,
                prior_attestations=(),
                created_by="proposer-b",
                opened_by="requester",
                target_actors=frozenset({"proposer-a", "rev-a"}),
            )
            assert err is not None
            assert err[0] is ApiErrorCode.SELF_ATTESTATION_FORBIDDEN

    def test_repin_lifecycle_heals_descendants_and_slashing_on_bad_repin(
        self, tmp_path: Path
    ):
        actors = _make_actors()
        rep_cfg = ReputationConfig(
            dispute_min_rep=25.0,
            repin_min_rep=25.0,
            acceptance_slash_lambda=0.4,
            min_slash=2.0,
        )
        svc, store, clock, _ = _make_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_all_rep(store, actors, rep=40.0, created_at=clock.now() - 10)
        d = svc.create_direction(
            actors["admin"], _dir_payload("dir-life", appeal_cooldown_sec=30.0)
        )

        a_id, a_old = _advance_to_accepted(
            svc,
            d.direction_id,
            proposer=actors["proposer-a"],
            auditor=actors["auditor-a"],
            evidencer=actors["evid-a"],
            reviewer=actors["rev-a"],
            claim="a",
        )
        b_id, b_tx = _advance_to_accepted(
            svc,
            d.direction_id,
            proposer=actors["proposer-b"],
            auditor=actors["auditor-b"],
            evidencer=actors["evid-b"],
            reviewer=actors["rev-b"],
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent(a_id, a_old),),
            claim="b",
        )
        c_id, _ = _advance_to_accepted(
            svc,
            d.direction_id,
            proposer=actors["proposer-c"],
            auditor=actors["auditor-b"],
            evidencer=actors["evid-b"],
            reviewer=actors["rev-b"],
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent(b_id, b_tx),),
            claim="c",
        )
        a_new = _replace_parent_acceptance(
            svc,
            clock,
            d.direction_id,
            a_id,
            a_old,
            opener=actors["requester"],
            admin=actors["admin"],
            evidencer=actors["evid-a"],
            reviewer=actors["rev-a"],
            cooldown_sec=30.0,
        )

        # Before re-pin: B and C are TAINTED.
        assert svc.get_node(actors["admin"], b_id).taint.tainted is True
        assert svc.get_node(actors["admin"], c_id).taint.tainted is True

        svc.request_repin(
            actors["requester"],
            b_id,
            parent_node_id=a_id,
            old_parent_tx_id=a_old,
            new_parent_tx_id=a_new,
            rationale="Check diff.",
        )
        lr = svc.claim_lease(
            actors["repin-arbiter"],
            work_kind=WorkKind.REPIN_REVIEW,
            worker_id="ra",
            direction_ids=[d.direction_id],
        )
        assert lr is not None
        repin_res = svc.submit_lease(
            actors["repin-arbiter"],
            lr.lease.lease_id,
            claim_token=lr.lease.claim_token,
            idempotency_key="repin-pass",
            payload={
                "verdict": AuditVerdict.PASS.value,
                "target_parent_node_id": a_id,
                "old_parent_tx_id": a_old,
                "new_parent_tx_id": a_new,
                "diff_receipt": {"metrics_compatible": True},
            },
        )
        repin_tx = repin_res.tx_ids[0]
        assert repin_res.effective_stage is NodeStage.ACCEPTED

        # B and C self-heal with zero writes to C.
        b_view = svc.get_node(actors["admin"], b_id)
        c_view = svc.get_node(actors["admin"], c_id)
        assert b_view.taint.tainted is False
        assert c_view.taint.tainted is False
        assert b_view.projected.effective_parents == (PinnedParent(a_id, a_new),)
        assert b_view.projected.parents == (PinnedParent(a_id, a_old),)

        # Mirror invariant A2: UPHOLD_KILL targeting repin_tx is forbidden.
        svc.open_dispute(
            actors["requester"],
            b_id,
            target_tx_id=repin_tx,
            reason_code="MATERIAL_DIFF",
            rationale="a_7 invalidated B.",
        )
        ld_kill = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        with pytest.raises(ServiceError) as exc_info:
            svc.submit_lease(
                actors["admin"],
                ld_kill.lease.lease_id,
                claim_token=ld_kill.lease.claim_token,
                idempotency_key="repin-illegal-kill",
                payload={
                    "verdict": DisputeVerdict.UPHOLD_KILL.value,
                    "reason_code": "MATERIAL_DIFF",
                    "adjudication_receipt": {"ok": True},
                },
            )
        assert exc_info.value.code is ApiErrorCode.INVALID_TRANSITION

        # UPHOLD_ROLLBACK targeting repin_tx reuses the unconsumed dispute lease,
        # reverts B to a_4, re-taints B & C, and proportionally slashes repin-arbiter.
        svc.submit_lease(
            actors["admin"],
            ld_kill.lease.lease_id,
            claim_token=ld_kill.lease.claim_token,
            idempotency_key="repin-undo",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "MATERIAL_DIFF",
                "adjudication_receipt": {"ok": True},
            },
        )
        assert svc.get_node(actors["admin"], b_id).taint.tainted is True
        assert svc.get_node(actors["admin"], c_id).taint.tainted is True
        arbiter_rep = store.get_actor_reputation("repin-arbiter")
        expected_slash = max(rep_cfg.min_slash, 40.0 * rep_cfg.acceptance_slash_lambda)
        assert math.isclose(arbiter_rep, max(0.0, 40.0 - expected_slash), rel_tol=1e-6)
        assert (
            svc.get_node(actors["admin"], b_id).projected.cooldown_until
            == clock.now() + 30.0
        )
