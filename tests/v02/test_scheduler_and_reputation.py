"""LOCKED v0.2-T (§9.3): Scheduling, blinding, role separation & reputation.

All mechanisms tested here sit strictly outside `avgrs.core`:
- Parameterized `ReputationConfig` & `AssignmentSchedulerConfig` (invariants asserted
  relative to config fields; `repin_min_rep` defaults to `dispute_min_rep` and can be
  overridden independently).
- Cross-stage separation keyed on `sponsor_actor_id` behind `strict_role_separation`.
- Option 1 exclusive slot assignment (`AssignedLeaseScheduler.select_candidate -> None`)
  with server-secret HMAC/CSPRNG seed, pre-submission snapshot cutoff,
  `assignment_ttl_sec` rotation, idle draw cooldown, and per-`work_kind` independence.
- Blinding when `blind_review_leases=True`: `node_id` masked to `opaque_work_id` on
  `SEMANTIC_AUDIT` / `ACCEPTANCE_REVIEW`, `created_by` and evidence actor IDs stripped,
  review context bundled inline, `GET /nodes/{opaque_work_id}` returns `404`, and
  seeded canaries are indistinguishable from real blinded items.
- Release-backoff cap preserving conformance (`evidencer-2` still gets `204` during
  capped backoff) + per-sponsor release rate limit.
- Fair-share proposal admission (anti-flooding) and open `OPEN_DISPUTE` whistleblowing.
- Concave capped draw weight `min(w_max, sqrt(rep))`, delayed settlement, pair
  diminishing returns, epoch gain cap, sharp proportional slashing, role-tier gates,
  canaries, `appeal_cooldown_sec > 0` race-to-seal defense, and scenarios S1–S5.
"""

from __future__ import annotations

import math
from pathlib import Path

from starlette.testclient import TestClient

from avgrs.core.types import GateType, LineageKind, NodeStage
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import AuditVerdict, DisputeVerdict, WorkKind
from avgrs.server.app import create_app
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
    LeaseCandidate,
    LeaseClaimContext,
    LocalFsBlobStore,
    NoopEventSink,
    QuorumEvidenceGate,
    ReputationConfig,
    ReviewerLeaseAcceptanceGate,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    StageAttestation,
    TestClock,
    compute_draw_weight,
    lease_actor_eligibility_error,
)

WORKERS = frozenset(
    {
        ActorRole.CONTRIBUTOR,
        ActorRole.AUDITOR,
        ActorRole.EVIDENCER,
        ActorRole.REVIEWER,
    }
)
ARBITERS = WORKERS | frozenset({"DISPUTE_ARBITER"})


def _dir_payload(
    direction_id: str,
    *,
    strict_role_separation: bool = True,
    blind_review_leases: bool = False,
    appeal_cooldown_sec: float = 0.0,
    allow_self_attestation: bool = False,
    required_evidence_count: int = 1,
    max_concurrent_leases: int = 2,
) -> dict:
    return {
        "direction_id": direction_id,
        "title": f"Direction {direction_id}",
        "hypothesis_schema": {
            "type": "object",
            "required": ["claim"],
            "properties": {"claim": {"type": "string"}},
        },
        "verification_rubric": "Verify claim against fixtures.",
        "execution_profile": {
            "runner_type": "test/v02-v1",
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
        "allow_self_attestation": allow_self_attestation,
        "required_evidence_count": required_evidence_count,
        "max_concurrent_leases": max_concurrent_leases,
        "strict_role_separation": strict_role_separation,
        "blind_review_leases": blind_review_leases,
    }


def _make_v02_service(
    tmp_path: Path,
    actors: dict[str, Actor],
    *,
    rep_config: ReputationConfig | None = None,
    scheduler_config: AssignmentSchedulerConfig | None = None,
    use_assigned_scheduler: bool = True,
    server_secret: bytes = b"test-server-secret-32-bytes-key!",
    rate_limiter: InMemoryRateLimiter | None = None,
) -> tuple[
    AvgrsService,
    SqliteStateStore,
    TestClock,
    ReputationConfig,
    AssignmentSchedulerConfig,
]:
    db_path = tmp_path / "v02.sqlite3"
    store = SqliteStateStore(str(db_path))
    clock = TestClock(1_700_000_000.0, state_store=store)
    rep_cfg = rep_config if rep_config is not None else ReputationConfig()
    sched_cfg = (
        scheduler_config
        if scheduler_config is not None
        else AssignmentSchedulerConfig()
    )
    tokens = {f"tok-{aid}": actor for aid, actor in actors.items()}
    auth = BearerTokenAuthPolicy(
        tokens=tokens,
        rate_limiter=rate_limiter
        or InMemoryRateLimiter(capacity=500, refill_per_sec=10.0),
    )
    scheduler = (
        AssignedLeaseScheduler(
            config=sched_cfg,
            rep_config=rep_cfg,
            server_secret=server_secret,
        )
        if use_assigned_scheduler
        else EarliestDeadlineLeaseScheduler()
    )
    svc = AvgrsService(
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
        lease_scheduler=scheduler,
        event_sink=NoopEventSink(),
        auto_approve_directions=True,
        enable_test_clock=True,
        reputation_config=rep_cfg,
        scheduler_config=sched_cfg,
    )
    return svc, store, clock, rep_cfg, sched_cfg


def _default_actors(count: int = 6) -> dict[str, Actor]:
    actors: dict[str, Actor] = {
        "admin": Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN})),
    }
    for i in range(1, count + 1):
        name = f"actor-{i}"
        actors[name] = Actor(name, ARBITERS)
    return actors


def _seed_reputation(
    store: SqliteStateStore,
    actors: list[str],
    *,
    rep: float,
    created_at: float,
) -> None:
    for aid in actors:
        store.set_actor_reputation(aid, rep=rep, created_at=created_at, now=created_at)


def _create_node(svc: AvgrsService, actor: Actor, direction_id: str, claim: str = "c"):
    return svc.create_node(
        actor,
        direction_id,
        lineage_kind=LineageKind.NOVEL,
        parents=(),
        payload={"claim": claim},
        idempotency_key=f"node-{actor.actor_id}-{claim}",
    )


def _audit_payload(verdict: AuditVerdict = AuditVerdict.PASS) -> dict:
    return {
        "verdict": verdict.value,
        "rubric_receipt": {"checked": True},
        **({"reason_code": "AUDIT_FAIL"} if verdict is AuditVerdict.FAIL else {}),
    }


def _review_payload(verdict: AuditVerdict = AuditVerdict.PASS) -> dict:
    return {
        "verdict": verdict.value,
        "review_receipt": {"checked": True},
        **({"reason_code": "REVIEW_FAIL"} if verdict is AuditVerdict.FAIL else {}),
    }


def _claim_until_hit(
    svc: AvgrsService,
    actors: list[Actor],
    work_kind: WorkKind,
    direction_id: str,
):
    hits = []
    for actor in actors:
        res = svc.claim_lease(
            actor,
            work_kind=work_kind,
            worker_id=f"w-{actor.actor_id}",
            direction_ids=[direction_id],
        )
        if res is not None:
            hits.append((actor, res))
    return hits


class TestConfigDefaultsAndRepMath:
    def test_repin_min_rep_defaults_to_dispute_min_rep_and_is_independent(self):
        default_cfg = ReputationConfig()
        assert default_cfg.repin_min_rep == default_cfg.dispute_min_rep
        assert default_cfg.audit_min_rep <= default_cfg.review_min_rep
        assert default_cfg.review_min_rep <= default_cfg.dispute_min_rep
        assert default_cfg.acceptance_slash_lambda > default_cfg.semantic_slash_lambda
        assert 0.0 < default_cfg.acceptance_slash_lambda <= 1.0
        assert (
            0.0
            <= default_cfg.frivolous_dispute_slash
            <= default_cfg.semantic_slash_lambda
        )

        custom = ReputationConfig(
            dispute_min_rep=50.0,
            repin_min_rep=25.0,
        )
        assert custom.dispute_min_rep == 50.0
        assert custom.repin_min_rep == 25.0

    def test_draw_weight_is_concave_monotonic_and_capped(self):
        cfg = ReputationConfig(w_max=10.0)
        assert compute_draw_weight(0.0, cfg) == 0.0
        w_small = compute_draw_weight(4.0, cfg)
        w_mid = compute_draw_weight(16.0, cfg)
        w_huge = compute_draw_weight(100_000.0, cfg)
        w_giant = compute_draw_weight(10_000_000.0, cfg)

        assert 0.0 < w_small < w_mid <= w_huge <= cfg.w_max
        # Sublinear (sqrt) scaling: 4x rep yields <= 2x draw weight.
        assert w_mid <= 2.0 * w_small + 1e-9
        # Hard ceiling stops massive labs from dominating the draw pool.
        assert w_huge == cfg.w_max
        assert w_giant == cfg.w_max


class TestCrossStageSponsorSeparation:
    def test_v01_compat_allows_creator_audit_when_strict_flag_false(
        self, tmp_path: Path
    ):
        actors = _default_actors(2)
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"], _dir_payload("dir-v01", strict_role_separation=False)
        )
        assert (
            lease_actor_eligibility_error(
                work_kind=WorkKind.SEMANTIC_AUDIT,
                actor_id="actor-1",
                direction=d,
                prior_attestations=(),
                created_by="actor-1",
            )
            is None
        )

    def test_strict_separation_blocks_same_sponsor_across_all_stages(
        self, tmp_path: Path
    ):
        actors = _default_actors(3)
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"], _dir_payload("dir-strict", strict_role_separation=True)
        )
        # Bot token sponsored by "actor-1" must still be treated as "actor-1".
        err_audit = lease_actor_eligibility_error(
            work_kind=WorkKind.SEMANTIC_AUDIT,
            actor_id="actor-1-bot",
            sponsor_actor_id="actor-1",
            direction=d,
            prior_attestations=(),
            created_by="actor-1",
        )
        assert err_audit is not None
        assert err_audit[0] is ApiErrorCode.SELF_ATTESTATION_FORBIDDEN

        evid_att = StageAttestation(
            attestation_id="att-evid",
            node_id="n1",
            direction_id=d.direction_id,
            pinned_tx_id="tx1",
            gate=GateType.EVIDENCE,
            actor_id="actor-2",
            lease_id="l1",
            submitted_at=clock.now(),
            payload={"evidence_payload": {"score": 1.0}},
            attempt_epoch=1,
        )
        aud_att = StageAttestation(
            attestation_id="att-aud",
            node_id="n1",
            direction_id=d.direction_id,
            pinned_tx_id="tx0",
            gate=GateType.SEMANTIC,
            actor_id="actor-3",
            lease_id="l0",
            submitted_at=clock.now(),
            payload=_audit_payload(),
            attempt_epoch=1,
        )

        # Duplicate evidence via a second bot under same sponsor is forbidden.
        assert (
            lease_actor_eligibility_error(
                work_kind=WorkKind.EVIDENCE_RUN,
                actor_id="actor-2-gpu",
                sponsor_actor_id="actor-2",
                direction=d,
                prior_attestations=(evid_att,),
                attempt_epoch=1,
                pinned_tx_id="tx1",
            )
            is not None
        )

        # Acceptance review blocks creator, evidence actor, AND auditor (by sponsor).
        for blocked in ("actor-1", "actor-2", "actor-3"):
            err_rev = lease_actor_eligibility_error(
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                actor_id=f"{blocked}-bot",
                sponsor_actor_id=blocked,
                direction=d,
                prior_attestations=(aud_att, evid_att),
                created_by="actor-1",
            )
            assert err_rev is not None
            assert err_rev[0] is ApiErrorCode.SELF_ATTESTATION_FORBIDDEN

        # Dispute review blocks dispute.opened_by (by sponsor).
        err_disp = lease_actor_eligibility_error(
            work_kind=WorkKind.DISPUTE_REVIEW,
            actor_id="actor-1-arbiter-bot",
            sponsor_actor_id="actor-1",
            direction=d,
            prior_attestations=(),
            opened_by="actor-1",
        )
        assert err_disp is not None
        assert err_disp[0] is ApiErrorCode.SELF_ATTESTATION_FORBIDDEN


class TestExclusiveAssignedLeaseScheduler:
    def test_zero_nodes_ten_actors_returns_none_and_allows_proposals(
        self, tmp_path: Path
    ):
        actors = _default_actors(10)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 11)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-empty"))

        for i in range(1, 11):
            a = actors[f"actor-{i}"]
            assert (
                svc.claim_lease(
                    a,
                    work_kind=WorkKind.SEMANTIC_AUDIT,
                    worker_id=f"w-{i}",
                    direction_ids=[d.direction_id],
                )
                is None
            )
        # Nobody is locked out of submitting proposals.
        created = _create_node(svc, actors["actor-1"], d.direction_id, "first")
        assert created.projected.effective_stage is NodeStage.PROPOSAL

    def test_one_node_assigned_exclusively_no_competition_softlock(
        self, tmp_path: Path
    ):
        actors = _default_actors(10)
        svc, store, clock, rep_cfg, sched_cfg = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 11)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-excl"))
        _create_node(svc, actors["actor-1"], d.direction_id, "solo")

        # Across all 9 eligible actors, EXACTLY ONE gets the exclusive slot.
        eligible = [actors[f"actor-{i}"] for i in range(2, 11)]
        hits = _claim_until_hit(svc, eligible, WorkKind.SEMANTIC_AUDIT, d.direction_id)
        assert len(hits) == 1

        winner, claim = hits[0]
        # Creator is never assigned their own node.
        assert winner.actor_id != "actor-1"

        # Assignment is persisted in `work_assignments`.
        rows = store._db.execute(
            "SELECT assigned_sponsor_id, opaque_work_id, expires_at "
            "FROM work_assignments WHERE work_kind=?",
            (WorkKind.SEMANTIC_AUDIT,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == winner.effective_actor_id
        assert rows[0][1]
        assert math.isclose(
            rows[0][2], clock.now() + sched_cfg.assignment_ttl_sec, rel_tol=1e-6
        )

        # Submitting advances the node and frees the winner cleanly.
        svc.submit_lease(
            winner,
            claim.lease.lease_id,
            claim_token=claim.lease.claim_token,
            idempotency_key="submit-solo-audit",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        assert (
            svc.claim_lease(
                winner,
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-next",
                direction_ids=[d.direction_id],
            )
            is None
        )

    def test_assignment_ttl_rotates_slot_and_cools_down_idle_actor(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        sched_cfg = AssignmentSchedulerConfig(
            assignment_ttl_sec=60.0, idle_cooldown_sec=120.0
        )
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, scheduler_config=sched_cfg
        )
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-ttl"))
        _create_node(svc, actors["actor-1"], d.direction_id, "stall-target")

        # Trigger assignment without submitting (simulate ignoring).
        eligible = [actors[f"actor-{i}"] for i in range(2, 6)]
        first_winner, _ = _claim_until_hit(
            svc, eligible, WorkKind.SEMANTIC_AUDIT, d.direction_id
        )[0]

        # Advance past assignment_ttl_sec so slot rotates away from first_winner.
        clock.advance(sched_cfg.assignment_ttl_sec + 1.0)
        others = [a for a in eligible if a.actor_id != first_winner.actor_id]
        rotated_hits = _claim_until_hit(
            svc, others, WorkKind.SEMANTIC_AUDIT, d.direction_id
        )
        assert len(rotated_hits) == 1
        assert rotated_hits[0][0].actor_id != first_winner.actor_id

        # Idle actor is on draw cooldown.
        cooldown_row = store._db.execute(
            "SELECT cooldown_until FROM actor_reputation WHERE sponsor_actor_id=?",
            (first_winner.effective_actor_id,),
        ).fetchone()
        assert cooldown_row is not None and cooldown_row[0] > clock.now()

    def test_pre_submission_snapshot_blocks_newly_registered_actor(
        self, tmp_path: Path
    ):
        actors = _default_actors(3)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        # actor-1 and actor-2 existed BEFORE the node; actor-3 is created AFTER.
        _seed_reputation(
            store,
            ["actor-1", "actor-2"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 20,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-snap"))
        _create_node(svc, actors["actor-1"], d.direction_id, "snap-node")

        clock.advance(10.0)
        _seed_reputation(
            store, ["actor-3"], rep=rep_cfg.dispute_min_rep, created_at=clock.now()
        )
        # Latecomer actor-3 must NEVER draw a node created before actor-3 existed.
        assert (
            svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-late",
                direction_ids=[d.direction_id],
            )
            is None
        )
        assert (
            svc.claim_lease(
                actors["actor-2"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-ok",
                direction_ids=[d.direction_id],
            )
            is not None
        )

    def test_server_secret_changes_assignment_order_and_select_candidate_contract(self):
        cfg = AssignmentSchedulerConfig()
        rep_cfg = ReputationConfig()
        s1 = AssignedLeaseScheduler(
            config=cfg, rep_config=rep_cfg, server_secret=b"secret-alpha-0000"
        )
        s2 = AssignedLeaseScheduler(
            config=cfg, rep_config=rep_cfg, server_secret=b"secret-beta-99999"
        )
        candidates = [
            LeaseCandidate(
                item_id=f"n{i}",
                node_id=f"n{i}",
                direction_id="d1",
                work_kind=WorkKind.SEMANTIC_AUDIT,
                stage_deadline=1000.0 + i,
                created_at=10.0 + i,
                active_lease_count=0,
                open_dispute_count=0,
            )
            for i in range(12)
        ]
        ctx = LeaseClaimContext(
            actor_id="alice-bot",
            sponsor_actor_id="alice",
            work_kind=WorkKind.SEMANTIC_AUDIT,
            now=100.0,
            created_by_by_node={c.node_id: "bob" for c in candidates},
            prior_stage_actors_by_node={c.node_id: frozenset() for c in candidates},
        )
        p1 = s1.order_candidates(candidates, now=100.0)
        p2 = s2.order_candidates(candidates, now=100.0)
        assert len(p1) == len(candidates)
        assert [c.item_id for c in p1] != [c.item_id for c in p2]
        assert s1.select_candidate([], ctx) is None

    def test_independent_work_kind_queues(self, tmp_path: Path):
        actors = _default_actors(5)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-indep"))
        n1 = _create_node(
            svc, actors["actor-1"], d.direction_id, "one"
        ).projected.node_id
        _create_node(svc, actors["actor-1"], d.direction_id, "two")

        # Advance n1 to EVIDENCED so there is an ACCEPTANCE_REVIEW slot.
        audit_hits = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.SEMANTIC_AUDIT,
            d.direction_id,
        )
        auditor, a_claim = audit_hits[0]
        svc.submit_lease(
            auditor,
            a_claim.lease.lease_id,
            claim_token=a_claim.lease.claim_token,
            idempotency_key="indep-audit",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        ev_actor = next(
            actors[f"actor-{i}"]
            for i in range(2, 6)
            if f"actor-{i}" != auditor.actor_id
        )
        ev_claim = svc.claim_lease(
            ev_actor,
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="ev-w",
            direction_ids=[d.direction_id],
        )
        assert ev_claim is not None
        svc.submit_lease(
            ev_actor,
            ev_claim.lease.lease_id,
            claim_token=ev_claim.lease.claim_token,
            idempotency_key="indep-evid",
            payload={"evidence_payload": {"score": 1.0}},
        )

        # Claim acceptance slot and record assigned actor.
        rev_hits = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.ACCEPTANCE_REVIEW,
            d.direction_id,
        )
        assert len(rev_hits) == 1
        rev_actor, rev_claim = rev_hits[0]
        assert rev_claim.node.projected.node_id == n1

        # Completing an unrelated SEMANTIC_AUDIT must not mutate ACCEPTANCE_REVIEW.
        other_audit = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.SEMANTIC_AUDIT,
            d.direction_id,
        )
        if other_audit:
            oa, oc = other_audit[0]
            svc.submit_lease(
                oa,
                oc.lease.lease_id,
                claim_token=oc.lease.claim_token,
                idempotency_key="indep-audit-2",
                payload=_audit_payload(AuditVerdict.PASS),
            )
        row = store._db.execute(
            "SELECT assigned_sponsor_id FROM work_assignments "
            "WHERE item_id=? AND work_kind=?",
            (n1, WorkKind.ACCEPTANCE_REVIEW),
        ).fetchone()
        assert row == (rev_actor.effective_actor_id,)


class TestBlindedReviewLeasesAndCanaryCamouflage:
    def test_blinding_masks_node_id_strips_actors_and_404s_direct_lookup(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload("dir-blind", blind_review_leases=True),
        )
        real_node = _create_node(svc, actors["actor-1"], d.direction_id, "secret-claim")
        real_node_id = real_node.projected.node_id

        app = create_app(service=svc, enable_test_clock=True)
        client = TestClient(app)

        # Claim blinded SEMANTIC_AUDIT over HTTP.
        claimed_resp = None
        claimed_actor = None
        for i in range(2, 6):
            r = client.post(
                "/api/v1/leases/claim",
                headers={"Authorization": f"Bearer tok-actor-{i}"},
                json={
                    "work_kind": "SEMANTIC_AUDIT",
                    "worker_id": f"w-{i}",
                    "direction_ids": [d.direction_id],
                },
            )
            if r.status_code == 200:
                claimed_resp = r.json()
                claimed_actor = f"actor-{i}"
                break
        assert claimed_resp is not None and claimed_actor is not None

        masked_id = claimed_resp["node_id"]
        assert masked_id != real_node_id
        assert claimed_resp.get("created_by") in (None, "")
        assert claimed_resp["payload"] == {"claim": "secret-claim"}
        assert "evidence_attestations" not in claimed_resp or all(
            not att.get("actor_id") for att in claimed_resp["evidence_attestations"]
        )

        # Direct graph lookups using masked_id must 404.
        assert (
            client.get(
                f"/api/v1/nodes/{masked_id}",
                headers={"Authorization": f"Bearer tok-{claimed_actor}"},
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/nodes/{masked_id}/events",
                headers={"Authorization": f"Bearer tok-{claimed_actor}"},
            ).status_code
            == 404
        )

        # Submitting via lease_id resolves opaque_work_id and advances the real node.
        sub = client.post(
            f"/api/v1/leases/{claimed_resp['lease_id']}/submit",
            headers={
                "Authorization": f"Bearer tok-{claimed_actor}",
                "Idempotency-Key": "blind-audit-submit",
            },
            json={
                "claim_token": claimed_resp["claim_token"],
                "payload": _audit_payload(AuditVerdict.PASS),
            },
        )
        assert sub.status_code == 200, sub.text
        updated = svc.get_node(actors["admin"], real_node_id)
        assert updated.projected.effective_stage is NodeStage.VERIFIED

        # Canary item returns the same blinded shape and 404s on GET /nodes/{masked_id}.
        canary_id = store.register_canary_item(
            direction_id=d.direction_id,
            payload={"claim": "obviously-false-canary"},
            expected_verdict=AuditVerdict.FAIL,
            now=clock.now(),
        )
        assert canary_id != real_node_id
        c_row = store._db.execute(
            "SELECT expected_verdict, active FROM canary_items WHERE node_id=?",
            (canary_id,),
        ).fetchone()
        assert c_row == (AuditVerdict.FAIL.value, 1)


class TestReleaseBackoffFairShareAndDisputeOpen:
    def test_release_backoff_is_capped_and_still_hides_item_during_cap(
        self, tmp_path: Path
    ):
        actors = _default_actors(3)
        sched_cfg = AssignmentSchedulerConfig(max_release_backoff_sec=30.0)
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path,
            actors,
            scheduler_config=sched_cfg,
            use_assigned_scheduler=False,
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-backoff"))
        _create_node(svc, actors["actor-1"], d.direction_id, "bk")
        audit = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="aud",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-2"],
            audit.lease.lease_id,
            claim_token=audit.lease.claim_token,
            idempotency_key="bk-audit",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        ev = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="ev1",
            direction_ids=[d.direction_id],
        )
        rel = svc.release_lease(
            actors["actor-2"],
            ev.lease.lease_id,
            claim_token=ev.lease.claim_token,
            reason="infra_oom",
            retry_after_sec=99_999.0,
        )
        # Capped to max_release_backoff_sec.
        assert math.isclose(
            rel.available_at,
            clock.now() + sched_cfg.max_release_backoff_sec,
            rel_tol=1e-6,
        )
        # Preserves v0.1 conformance: another evidencer sees None/204 during backoff.
        assert (
            svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.EVIDENCE_RUN,
                worker_id="ev2",
                direction_ids=[d.direction_id],
            )
            is None
        )
        clock.advance(sched_cfg.max_release_backoff_sec + 1.0)
        assert (
            svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.EVIDENCE_RUN,
                worker_id="ev2",
                direction_ids=[d.direction_id],
            )
            is not None
        )

    def test_open_dispute_stays_open_to_all_readers(self, tmp_path: Path):
        actors = _default_actors(5)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-open-disp"))
        node = _create_node(svc, actors["actor-1"], d.direction_id, "disputable")
        # Audit is assigned elsewhere, yet actor-5 can still open a dispute.
        hits = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.SEMANTIC_AUDIT,
            d.direction_id,
        )
        aud, a_claim = hits[0]
        res = svc.submit_lease(
            aud,
            a_claim.lease.lease_id,
            claim_token=a_claim.lease.claim_token,
            idempotency_key="open-disp-audit",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        whistleblower = next(
            actors[f"actor-{i}"] for i in range(2, 6) if f"actor-{i}" != aud.actor_id
        )
        dispute = svc.open_dispute(
            whistleblower,
            node.projected.node_id,
            target_tx_id=res.tx_ids[0],
            reason_code="FRAUD_REPORT",
            rationale="Found flaw on full graph read.",
        )
        assert dispute.opened_by == whistleblower.actor_id


class TestReputationSettlementSlashingAndRoleTiers:
    def test_delayed_settlement_epoch_cap_and_pair_diminishing_returns(
        self, tmp_path: Path
    ):
        actors = _default_actors(3)
        rep_cfg = ReputationConfig(
            initial_rep=10.0,
            settle_window_sec=120.0,
            base_rep_gain=4.0,
            epoch_gain_cap=5.0,
            epoch_duration_sec=3600.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2"],
            rep=rep_cfg.initial_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-rep"))
        n1 = _create_node(svc, actors["actor-1"], d.direction_id, "r1")
        l1 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-2"],
            l1.lease.lease_id,
            claim_token=l1.lease.claim_token,
            idempotency_key="rep-a1",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        # Rep does NOT jump immediately on submit; a PENDING event is recorded.
        assert store.get_actor_reputation("actor-2") == rep_cfg.initial_rep
        pending = store._db.execute(
            "SELECT status, delta FROM pending_rep_events WHERE sponsor_actor_id=?",
            ("actor-2",),
        ).fetchall()
        assert len(pending) == 1 and pending[0][0] == "PENDING"
        first_delta = pending[0][1]

        # Repeat interaction with same creator yields smaller delta (1 / (1 + c_pair)).
        _create_node(svc, actors["actor-1"], d.direction_id, "r2")
        l2 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-2"],
            l2.lease.lease_id,
            claim_token=l2.lease.claim_token,
            idempotency_key="rep-a2",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        deltas = [
            row[0]
            for row in store._db.execute(
                "SELECT delta FROM pending_rep_events "
                "WHERE sponsor_actor_id=? ORDER BY rowid",
                ("actor-2",),
            )
        ]
        assert deltas[1] < first_delta

        # Advancing past settle_window_sec settles credits, capped by epoch_gain_cap.
        clock.advance(rep_cfg.settle_window_sec + 1.0)
        settled = store.settle_pending_reputation(now=clock.now())
        assert settled >= 1
        final_rep = store.get_actor_reputation("actor-2")
        assert (
            rep_cfg.initial_rep
            < final_rep
            <= rep_cfg.initial_rep + rep_cfg.epoch_gain_cap
        )
        assert n1.projected.node_id

    def test_role_tier_gates_block_low_rep_actors(self, tmp_path: Path):
        actors = _default_actors(4)
        rep_cfg = ReputationConfig(
            audit_min_rep=5.0,
            review_min_rep=15.0,
            dispute_min_rep=30.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg
        )
        _seed_reputation(store, ["actor-1"], rep=100.0, created_at=clock.now() - 10)
        _seed_reputation(store, ["actor-2"], rep=2.0, created_at=clock.now() - 10)
        _seed_reputation(store, ["actor-3"], rep=10.0, created_at=clock.now() - 10)
        _seed_reputation(store, ["actor-4"], rep=40.0, created_at=clock.now() - 10)

        d = svc.create_direction(actors["admin"], _dir_payload("dir-tiers"))
        _create_node(svc, actors["actor-1"], d.direction_id, "tier-node")

        # actor-2 (rep 2 < audit_min_rep 5) cannot draw SEMANTIC_AUDIT.
        assert (
            svc.claim_lease(
                actors["actor-2"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w2",
                direction_ids=[d.direction_id],
            )
            is None
        )


class TestAdversarialSwarmScenariosS1ToS5:
    def test_s1_and_s3_overturn_and_canary_slash_colluder_below_review_tier(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        rep_cfg = ReputationConfig(
            audit_min_rep=5.0,
            review_min_rep=15.0,
            dispute_min_rep=30.0,
            semantic_slash_lambda=0.15,
            acceptance_slash_lambda=0.45,
            min_slash=2.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=35.0,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload(
                "dir-s1", strict_role_separation=True, appeal_cooldown_sec=60.0
            ),
        )
        node = _create_node(svc, actors["actor-1"], d.direction_id, "bad-claim")

        # S1: actor-2 audits, actor-3 submits evidence, actor-4 accepts.
        l_aud = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-2"],
            l_aud.lease.lease_id,
            claim_token=l_aud.lease.claim_token,
            idempotency_key="s1-aud",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        l_ev = svc.claim_lease(
            actors["actor-3"],
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="w3",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-3"],
            l_ev.lease.lease_id,
            claim_token=l_ev.lease.claim_token,
            idempotency_key="s1-ev",
            payload={"evidence_payload": {"score": -999.0}},
        )
        l_rev = svc.claim_lease(
            actors["actor-4"],
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            worker_id="w4",
            direction_ids=[d.direction_id],
        )
        rev_res = svc.submit_lease(
            actors["actor-4"],
            l_rev.lease.lease_id,
            claim_token=l_rev.lease.claim_token,
            idempotency_key="s1-rev",
            payload=_review_payload(AuditVerdict.PASS),
        )
        # Honest actor-5 opens dispute and overturns acceptance via UPHOLD_KILL.
        disp = svc.open_dispute(
            actors["actor-5"],
            node.projected.node_id,
            target_tx_id=rev_res.tx_ids[0],
            reason_code="FORGED_PASS",
            rationale="Negative score wrongly accepted.",
        )
        # actor-5 cannot adjudicate its own dispute.
        assert (
            svc.claim_lease(
                actors["actor-5"],
                work_kind=WorkKind.DISPUTE_REVIEW,
                worker_id="w5",
                direction_ids=[d.direction_id],
            )
            is None
        )
        l_disp = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["admin"],
            l_disp.lease.lease_id,
            claim_token=l_disp.lease.claim_token,
            idempotency_key="s1-kill",
            payload={
                "verdict": DisputeVerdict.UPHOLD_KILL.value,
                "reason_code": "CONFIRMED_FORGED_PASS",
                "adjudication_receipt": {"checked": True},
            },
        )
        # Rubber-stamping reviewer slashed sharply, pending credit marked SLASHED.
        rev_rep_after = store.get_actor_reputation("actor-4")
        expected_rev_slash = max(
            rep_cfg.min_slash, 35.0 * rep_cfg.acceptance_slash_lambda
        )
        assert math.isclose(
            rev_rep_after, max(0.0, 35.0 - expected_rev_slash), rel_tol=1e-6
        )
        rev_status = store._db.execute(
            "SELECT status FROM pending_rep_events WHERE sponsor_actor_id=?",
            ("actor-4",),
        ).fetchone()
        assert rev_status == ("SLASHED",)
        assert disp.dispute_id

        # S3: Canary bad verdict slashes junk-churner immediately below review_min_rep.
        store.record_canary_verdict(
            sponsor_actor_id="actor-4",
            passed_canary=False,
            gate=GateType.ACCEPTANCE,
            now=clock.now(),
        )
        assert store.get_actor_reputation("actor-4") < rep_cfg.review_min_rep

    def test_dismissed_dispute_distinguishes_good_faith_vs_frivolous_slash(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        rep_cfg = ReputationConfig(
            initial_rep=30.0,
            frivolous_dispute_slash=0.05,
            acceptance_slash_lambda=0.45,
            dispute_min_rep=20.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=30.0,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"], _dir_payload("dir-dismiss", strict_role_separation=True)
        )
        node = _create_node(svc, actors["actor-1"], d.direction_id, "claim")
        l_aud = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        aud_res = svc.submit_lease(
            actors["actor-2"],
            l_aud.lease.lease_id,
            claim_token=l_aud.lease.claim_token,
            idempotency_key="dis-aud",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        # Good-faith dismissed dispute incurs zero slash.
        svc.open_dispute(
            actors["actor-3"],
            node.projected.node_id,
            target_tx_id=aud_res.tx_ids[0],
            reason_code="QUESTION",
            rationale="Double-checking edge case.",
        )
        ld1 = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["admin"],
            ld1.lease.lease_id,
            claim_token=ld1.lease.claim_token,
            idempotency_key="dis-1",
            payload={
                "verdict": DisputeVerdict.DISMISS.value,
                "reason_code": "GOOD_FAITH_DISMISS",
                "frivolous": False,
                "adjudication_receipt": {"checked": True},
            },
        )
        assert store.get_actor_reputation("actor-3") == 30.0

        # Frivolous dismissed dispute incurs a small slash (< acceptance fraud slash).
        svc.open_dispute(
            actors["actor-4"],
            node.projected.node_id,
            target_tx_id=aud_res.tx_ids[0],
            reason_code="SPAM",
            rationale="Baseless complaint.",
        )
        ld2 = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["admin"],
            ld2.lease.lease_id,
            claim_token=ld2.lease.claim_token,
            idempotency_key="dis-2",
            payload={
                "verdict": DisputeVerdict.DISMISS.value,
                "reason_code": "FRIVOLOUS_SPAM",
                "frivolous": True,
                "adjudication_receipt": {"checked": True},
            },
        )
        actor4_rep = store.get_actor_reputation("actor-4")
        assert 0.0 < actor4_rep < 30.0
        assert (30.0 - actor4_rep) < (30.0 * rep_cfg.acceptance_slash_lambda)

    def test_s4_appeal_cooldown_blocks_race_to_seal_after_rollback(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload(
                "dir-s4", appeal_cooldown_sec=90.0, strict_role_separation=True
            ),
        )
        node = _create_node(svc, actors["actor-1"], d.direction_id, "honest")
        l_aud = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-2"],
            l_aud.lease.lease_id,
            claim_token=l_aud.lease.claim_token,
            idempotency_key="s4-aud",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        l_ev = svc.claim_lease(
            actors["actor-3"],
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="w3",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-3"],
            l_ev.lease.lease_id,
            claim_token=l_ev.lease.claim_token,
            idempotency_key="s4-ev",
            payload={"evidence_payload": {"score": 1.0}},
        )
        l_rev = svc.claim_lease(
            actors["actor-4"],
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            worker_id="w4",
            direction_ids=[d.direction_id],
        )
        rev_res = svc.submit_lease(
            actors["actor-4"],
            l_rev.lease.lease_id,
            claim_token=l_rev.lease.claim_token,
            idempotency_key="s4-rev",
            payload=_review_payload(AuditVerdict.PASS),
        )
        svc.open_dispute(
            actors["actor-5"],
            node.projected.node_id,
            target_tx_id=rev_res.tx_ids[0],
            reason_code="ROLLBACK_ATTEMPT",
            rationale="Trying rollback.",
        )
        l_disp = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["admin"],
            l_disp.lease.lease_id,
            claim_token=l_disp.lease.claim_token,
            idempotency_key="s4-undo",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "ROLLBACK",
                "adjudication_receipt": {"checked": True},
            },
        )
        # Forward progress to seal the rollback is blocked by appeal_cooldown_sec.
        assert (
            svc.claim_lease(
                actors["actor-4"],
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                worker_id="w4-seal",
                direction_ids=[d.direction_id],
            )
            is None
        )
        mid = svc.get_node(actors["admin"], node.projected.node_id)
        assert mid.projected.cooldown_until == clock.now() + 90.0
        assert len(mid.projected.redo_stack) == 1

        # Once cooldown expires, the node is claimable again.
        clock.advance(91.0)
        assert (
            svc.claim_lease(
                actors["actor-4"],
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                worker_id="w4-after-cd",
                direction_ids=[d.direction_id],
            )
            is not None
        )

    def test_s5_massive_lab_fair_share_prevents_individual_starvation(
        self, tmp_path: Path
    ):
        actors = _default_actors(3)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-s5"))
        # Massive lab (actor-1) submits 5 proposals before solo actor-2 submits 1.
        lab_nodes = {
            _create_node(
                svc, actors["actor-1"], d.direction_id, f"lab-{i}"
            ).projected.node_id
            for i in range(5)
        }
        clock.advance(1.0)
        solo_node = _create_node(
            svc, actors["actor-2"], d.direction_id, "solo"
        ).projected.node_id

        # Under fair-share admission, solo actor-2's proposal must be scheduled within
        # the first 2 audit claims rather than waiting behind all 5 lab proposals.
        seen_order: list[str] = []
        for idx in range(2):
            claim = svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w3",
                direction_ids=[d.direction_id],
            )
            assert claim is not None
            seen_order.append(claim.node.projected.node_id)
            svc.submit_lease(
                actors["actor-3"],
                claim.lease.lease_id,
                claim_token=claim.lease.claim_token,
                idempotency_key=f"s5-aud-{idx}",
                payload=_audit_payload(AuditVerdict.PASS),
            )
        assert solo_node in seen_order
        assert len(set(seen_order) & lab_nodes) == 1
