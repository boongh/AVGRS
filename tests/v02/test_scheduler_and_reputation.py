"""LOCKED v0.2-T (§9.3): Scheduling, blinding, role separation & reputation.

All mechanisms tested here sit strictly outside `avgrs.core`:
- Parameterized `ReputationConfig` & `AssignmentSchedulerConfig` (invariants asserted
  relative to config fields; `repin_min_rep` defaults to `dispute_min_rep` and can be
  overridden independently).
- Cross-stage separation keyed on `sponsor_actor_id` behind `role_separation_mode`.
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

import pytest
from starlette.testclient import TestClient

from avgrs.core.types import GateType, LineageKind, NodeStage, PinnedParent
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
    ServiceError,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    StageAttestation,
    compute_draw_weight,
    lease_actor_eligibility_error,
)
from avgrs.service import TestClock as DeterministicClock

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
    role_separation_mode: str = "STRICT_NODE",
    credit_settlement_mode: str = "ON_TERMINAL",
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
        "role_separation_mode": role_separation_mode,
        "credit_settlement_mode": credit_settlement_mode,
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
    DeterministicClock,
    ReputationConfig,
    AssignmentSchedulerConfig,
]:
    db_path = tmp_path / "v02.sqlite3"
    store = SqliteStateStore(str(db_path))
    clock = DeterministicClock(1_700_000_000.0, state_store=store)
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


def _assignment_pool(count: int) -> dict[str, Actor]:
    # Only actors 2..count poll the assignment queues in these scenarios.
    actors = _default_actors(count)
    actors["actor-1"] = Actor("actor-1", frozenset({ActorRole.CONTRIBUTOR}))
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


def _reconcile_actor_rep(store: SqliteStateStore, sponsor_actor_id: str) -> float:
    """Replay `rep_ledger` in order and return the reconciled reputation balance."""
    total = 0.0
    rows = store._db.execute(
        "SELECT kind, delta, actual_slashed FROM rep_ledger "
        "WHERE sponsor_actor_id=? ORDER BY id",
        (sponsor_actor_id,),
    ).fetchall()
    for kind, delta, actual_slashed in rows:
        if kind not in {
            "CREDIT_PENDING",
            "CREDIT_VOIDED",
            "BOUNTY_PENDING",
            "BOUNTY_VOIDED",
        }:
            total += float(delta) - float(actual_slashed)
    return total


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

        custom = ReputationConfig(
            dispute_min_rep=50.0,
            repin_min_rep=25.0,
        )
        assert custom.dispute_min_rep == 50.0
        assert custom.repin_min_rep == 25.0

    def test_frivolous_slash_rate_is_a_fraction(self):
        config = ReputationConfig()
        assert hasattr(config, "frivolous_lambda")
        assert 0 <= config.frivolous_lambda <= 1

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
    def test_v01_compat_allows_creator_audit_when_mode_is_none(self, tmp_path: Path):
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
            actors["admin"], _dir_payload("dir-v01", role_separation_mode="NONE")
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
            actors["admin"],
            _dir_payload("dir-strict", role_separation_mode="STRICT_NODE"),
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
        actors = _assignment_pool(10)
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
            rows[0][2], clock.now() + sched_cfg.assignment_ttl_sec, abs_tol=1e-6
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
        actors = _assignment_pool(5)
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
        unclaimed_node = _create_node(
            svc, actors["actor-1"], d.direction_id, "stall-target"
        ).projected.node_id

        # 1. Genuinely unclaimed ASSIGNED reservation in `work_assignments`.
        eligible = [actors[f"actor-{i}"] for i in range(2, 6)]
        first_winner = eligible[0]
        others = [a for a in eligible if a.actor_id != first_winner.actor_id]
        store._db.execute(
            "INSERT INTO work_assignments("
            "item_id, work_kind, slot_idx, assigned_sponsor_id, opaque_work_id, "
            "assigned_at, expires_at, status) VALUES(?, ?, 0, ?, ?, ?, ?, 'ASSIGNED')",
            (
                unclaimed_node,
                WorkKind.SEMANTIC_AUDIT,
                first_winner.effective_actor_id,
                "opaque-unclaimed-1",
                clock.now(),
                clock.now() + sched_cfg.assignment_ttl_sec,
            ),
        )
        # Before assignment_ttl_sec elapses, others cannot steal the reservation.
        assert (
            _claim_until_hit(svc, others, WorkKind.SEMANTIC_AUDIT, d.direction_id) == []
        )

        # After assignment_ttl_sec elapses, slot rotates and idle actor cools down.
        clock.advance(sched_cfg.assignment_ttl_sec + 1.0)
        rotated_hits = _claim_until_hit(
            svc, others, WorkKind.SEMANTIC_AUDIT, d.direction_id
        )
        assert len(rotated_hits) == 1
        assert rotated_hits[0][0].actor_id != first_winner.actor_id

        cooldown_row = store._db.execute(
            "SELECT cooldown_until FROM actor_reputation WHERE sponsor_actor_id=?",
            (first_winner.effective_actor_id,),
        ).fetchone()
        assert cooldown_row is not None and cooldown_row[0] > clock.now()

        # 2. Separately: an unrenewed live CLAIMED lease (lease_until > now)
        # must NOT rotate past assignment_ttl_sec.
        _create_node(svc, actors["actor-1"], d.direction_id, "live-target")
        live_claim = None
        live_holder = None
        for a in others:
            res = svc.claim_lease(
                a,
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id=f"w-live-{a.actor_id}",
                direction_ids=[d.direction_id],
                requested_ttl_sec=180.0,
            )
            if res is not None:
                live_holder, live_claim = a, res
                break
        assert live_holder is not None and live_claim is not None
        clock.advance(sched_cfg.assignment_ttl_sec + 1.0)
        assert live_claim.lease.lease_until > clock.now()
        still_others = [a for a in others if a.actor_id != live_holder.actor_id]
        assert (
            _claim_until_hit(svc, still_others, WorkKind.SEMANTIC_AUDIT, d.direction_id)
            == []
        )

    def test_pre_submission_snapshot_blocks_newly_registered_actor(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        rep_cfg = ReputationConfig(
            audit_min_rep=5.0, review_min_rep=10.0, dispute_min_rep=20.0
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg
        )
        # Make the late sponsor the only one above the tier for each negative
        # check. A lucky draw for an earlier sponsor would hide a broken cutoff.
        _seed_reputation(
            store,
            ["actor-2"],
            rep=0,
            created_at=clock.now() - 20,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-snap"))
        node = _create_node(svc, actors["actor-1"], d.direction_id, "snap-node")

        clock.advance(10.0)
        _seed_reputation(
            store, ["actor-3"], rep=rep_cfg.dispute_min_rep, created_at=clock.now()
        )
        assert (
            svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-late",
                direction_ids=[d.direction_id],
            )
            is None
        )
        _seed_reputation(
            store, ["actor-2"], rep=rep_cfg.audit_min_rep, created_at=clock.now()
        )
        la = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w-ok",
            direction_ids=[d.direction_id],
        )
        assert la is not None
        aud_res = svc.submit_lease(
            actors["actor-2"],
            la.lease.lease_id,
            claim_token=la.lease.claim_token,
            idempotency_key="snap-audit",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        # Advance to EVIDENCED via a separate worker.
        le = svc.claim_lease(
            actors["actor-5"],
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="w-ev",
            direction_ids=[d.direction_id],
        )
        assert le is not None
        svc.submit_lease(
            actors["actor-5"],
            le.lease.lease_id,
            claim_token=le.lease.claim_token,
            idempotency_key="snap-ev",
            payload={"evidence_payload": {"score": 1.0}},
        )
        # ACCEPTANCE_REVIEW cutoff is also node.created_at -> actor-3 still gets None.
        assert (
            svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                worker_id="w-late-rev",
                direction_ids=[d.direction_id],
            )
            is None
        )

        # DISPUTE_REVIEW cutoff is dispute.opened_at: actor-3 (joined before dispute)
        # CAN draw it, while actor-4 (joined after dispute) gets None.
        _seed_reputation(store, ["actor-3"], rep=0, created_at=clock.now())
        clock.advance(5.0)
        svc.open_dispute(
            actors["actor-1"],
            node.projected.node_id,
            target_tx_id=aud_res.tx_ids[0],
            reason_code="SNAP_DISP",
            rationale="Check dispute cutoff.",
        )
        clock.advance(5.0)
        _seed_reputation(
            store, ["actor-4"], rep=rep_cfg.dispute_min_rep, created_at=clock.now()
        )
        assert (
            svc.claim_lease(
                actors["actor-4"],
                work_kind=WorkKind.DISPUTE_REVIEW,
                worker_id="w-late-disp",
                direction_ids=[d.direction_id],
            )
            is None
        )
        _seed_reputation(
            store, ["actor-3"], rep=rep_cfg.dispute_min_rep, created_at=clock.now()
        )
        assert (
            svc.claim_lease(
                actors["actor-3"],
                work_kind=WorkKind.DISPUTE_REVIEW,
                worker_id="w-ok-disp",
                direction_ids=[d.direction_id],
            )
            is not None
        )

    def test_repin_snapshot_cutoff_uses_repin_created_at(self, tmp_path: Path):
        actors = _default_actors(8)
        rep_cfg = ReputationConfig(
            audit_min_rep=5.0,
            review_min_rep=10.0,
            dispute_min_rep=20.0,
            repin_min_rep=30.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg
        )
        # Keep the original participants below repin_min_rep so only
        # actor-5 (pre-repin) can draw REPIN_REVIEW (actor-6 is post-repin).
        _seed_reputation(
            store,
            ["admin"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 20,
        )
        _seed_reputation(
            store,
            ["actor-2"],
            rep=rep_cfg.audit_min_rep,
            created_at=clock.now() - 20,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload("dir-repin-snap", appeal_cooldown_sec=30.0),
        )
        _seed_reputation(store, ["actor-7", "actor-8"], rep=0, created_at=clock.now())
        a = _create_node(svc, actors["actor-1"], d.direction_id, "a")
        a_id = a.projected.node_id
        for actor, wk, key, payload in (
            (actors["actor-2"], WorkKind.SEMANTIC_AUDIT, "ra", _audit_payload()),
            (
                actors["actor-3"],
                WorkKind.EVIDENCE_RUN,
                "re",
                {"evidence_payload": {"score": 1.0}},
            ),
            (actors["actor-4"], WorkKind.ACCEPTANCE_REVIEW, "rr", _review_payload()),
        ):
            if wk == WorkKind.ACCEPTANCE_REVIEW:
                _seed_reputation(
                    store,
                    ["actor-4"],
                    rep=rep_cfg.review_min_rep,
                    created_at=clock.now(),
                )
            cl = svc.claim_lease(
                actor,
                work_kind=wk,
                worker_id=f"w-{key}",
                direction_ids=[d.direction_id],
            )
            assert cl is not None
            res = svc.submit_lease(
                actor,
                cl.lease.lease_id,
                claim_token=cl.lease.claim_token,
                idempotency_key=key,
                payload=payload,
            )
        a_old = res.tx_ids[0]
        _seed_reputation(store, ["actor-4"], rep=0, created_at=clock.now())

        b = svc.create_node(
            actors["actor-1"],
            d.direction_id,
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent(a_id, a_old),),
            payload={"claim": "b"},
            idempotency_key="node-repin-b",
        )
        b_id = b.projected.node_id
        for actor, wk, key, payload in (
            (actors["actor-2"], WorkKind.SEMANTIC_AUDIT, "ba", _audit_payload()),
            (
                actors["actor-3"],
                WorkKind.EVIDENCE_RUN,
                "be",
                {"evidence_payload": {"score": 1.0}},
            ),
            (actors["actor-4"], WorkKind.ACCEPTANCE_REVIEW, "br", _review_payload()),
        ):
            if wk == WorkKind.ACCEPTANCE_REVIEW:
                _seed_reputation(
                    store,
                    ["actor-4"],
                    rep=rep_cfg.review_min_rep,
                    created_at=clock.now(),
                )
            cl = svc.claim_lease(
                actor,
                work_kind=wk,
                worker_id=f"w-{key}",
                direction_ids=[d.direction_id],
            )
            assert cl is not None
            svc.submit_lease(
                actor,
                cl.lease.lease_id,
                claim_token=cl.lease.claim_token,
                idempotency_key=key,
                payload=payload,
            )

        _seed_reputation(store, ["actor-4"], rep=0, created_at=clock.now())
        # Replace A's acceptance to a_new.
        svc.open_dispute(
            actors["actor-1"],
            a_id,
            target_tx_id=a_old,
            reason_code="REPL",
            rationale="Replace.",
        )
        ld = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-rs",
            direction_ids=[d.direction_id],
        )
        assert ld is not None
        svc.submit_lease(
            actors["admin"],
            ld.lease.lease_id,
            claim_token=ld.lease.claim_token,
            idempotency_key="rs-undo",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "REPL",
                "adjudication_receipt": {"ok": True},
            },
        )
        clock.advance(31.0)
        for index, name in enumerate(("actor-7", "actor-8")):
            _seed_reputation(
                store, [name], rep=rep_cfg.review_min_rep, created_at=clock.now()
            )
            actor = actors[name]
            lease = svc.claim_lease(
                actor,
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                worker_id=name,
                direction_ids=[d.direction_id],
            )
            assert lease is not None
            res = svc.submit_lease(
                actor,
                lease.lease.lease_id,
                claim_token=lease.lease.claim_token,
                idempotency_key=f"rs-reacc-{index}",
                payload=_review_payload(),
            )
            assert res.gate_outcome.value == ("PENDING" if index == 0 else "COMMIT")
        a_new = res.tx_ids[0]

        # actor-5 joins after B.created_at but BEFORE repin.created_at.
        clock.advance(10.0)
        _seed_reputation(store, ["actor-5"], rep=0, created_at=clock.now())
        clock.advance(5.0)
        svc.request_repin(
            actors["actor-1"],
            b_id,
            parent_node_id=a_id,
            old_parent_tx_id=a_old,
            new_parent_tx_id=a_new,
            rationale="Check repin cutoff.",
        )
        # actor-6 joins AFTER repin.created_at.
        clock.advance(5.0)
        _seed_reputation(
            store, ["actor-6"], rep=rep_cfg.repin_min_rep, created_at=clock.now()
        )
        assert (
            svc.claim_lease(
                actors["actor-6"],
                work_kind=WorkKind.REPIN_REVIEW,
                worker_id="w-late-repin",
                direction_ids=[d.direction_id],
            )
            is None
        )
        _seed_reputation(
            store, ["actor-5"], rep=rep_cfg.repin_min_rep, created_at=clock.now()
        )
        assert (
            svc.claim_lease(
                actors["actor-5"],
                work_kind=WorkKind.REPIN_REVIEW,
                worker_id="w-ok-repin",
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
        actors = _assignment_pool(5)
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

        # Advance n1 to EVIDENCED so there is an ACCEPTANCE_REVIEW slot.
        audit_hits = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.SEMANTIC_AUDIT,
            d.direction_id,
        )
        assert len(audit_hits) == 1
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
        _create_node(svc, actors["actor-1"], d.direction_id, "two")
        other_audit = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.SEMANTIC_AUDIT,
            d.direction_id,
        )
        assert len(other_audit) == 1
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
        actors = _assignment_pool(5)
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
        assert claimed_resp["node"].get("created_by") in (None, "")
        assert claimed_resp["payload"] == {"claim": "secret-claim"}
        assert not claimed_resp["node"].get("evidence_attestations")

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

        # Claim the seeded canary over HTTP and assert identical blinded shape/keys
        # and 404 on direct node/events lookups.
        canary_resp = None
        canary_actor = None
        for i in range(2, 6):
            r = client.post(
                "/api/v1/leases/claim",
                headers={"Authorization": f"Bearer tok-actor-{i}"},
                json={
                    "work_kind": "SEMANTIC_AUDIT",
                    "worker_id": f"wc-{i}",
                    "direction_ids": [d.direction_id],
                },
            )
            if r.status_code == 200:
                canary_resp = r.json()
                canary_actor = f"actor-{i}"
                break
        assert canary_resp is not None and canary_actor is not None
        assert set(canary_resp.keys()) == set(claimed_resp.keys())
        canary_masked_id = canary_resp["node_id"]
        assert canary_masked_id != canary_id
        assert canary_resp["node"].get("created_by") in (None, "")
        assert (
            client.get(
                f"/api/v1/nodes/{canary_masked_id}",
                headers={"Authorization": f"Bearer tok-{canary_actor}"},
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/nodes/{canary_masked_id}/events",
                headers={"Authorization": f"Bearer tok-{canary_actor}"},
            ).status_code
            == 404
        )

    def test_acceptance_review_blinding_masks_node_and_strips_evidence_actors(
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
            _dir_payload("dir-blind-acc", blind_review_leases=True),
        )
        node = _create_node(svc, actors["actor-1"], d.direction_id, "blind-acc-claim")
        real_node_id = node.projected.node_id

        la = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="wa",
            direction_ids=[d.direction_id],
        )
        assert la is not None
        svc.submit_lease(
            actors["actor-2"],
            la.lease.lease_id,
            claim_token=la.lease.claim_token,
            idempotency_key="blind-acc-aud",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        le = svc.claim_lease(
            actors["actor-3"],
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="we",
            direction_ids=[d.direction_id],
        )
        assert le is not None
        svc.submit_lease(
            actors["actor-3"],
            le.lease.lease_id,
            claim_token=le.lease.claim_token,
            idempotency_key="blind-acc-ev",
            payload={"evidence_payload": {"score": 0.9}},
        )

        client = TestClient(create_app(service=svc, enable_test_clock=True))
        r = client.post(
            "/api/v1/leases/claim",
            headers={"Authorization": "Bearer tok-actor-4"},
            json={
                "work_kind": "ACCEPTANCE_REVIEW",
                "worker_id": "wr",
                "direction_ids": [d.direction_id],
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        masked_id = body["node_id"]
        assert masked_id != real_node_id
        assert body["node"].get("created_by") in (None, "")
        assert body["payload"] == {"claim": "blind-acc-claim"}
        attestations = body["node"]["evidence_attestations"]
        assert len(attestations) == 1
        assert not attestations[0].get("actor_id")
        assert (
            client.get(
                f"/api/v1/nodes/{masked_id}",
                headers={"Authorization": "Bearer tok-actor-4"},
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/nodes/{masked_id}/events",
                headers={"Authorization": "Bearer tok-actor-4"},
            ).status_code
            == 404
        )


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
        d = svc.create_direction(
            actors["admin"], _dir_payload("dir-backoff", role_separation_mode="NONE")
        )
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
            abs_tol=1e-6,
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
        actors = _assignment_pool(5)
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 6)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-open-disp"))
        node = _create_node(svc, actors["actor-1"], d.direction_id, "disputable")
        # A different reader can challenge the assigned auditor.
        hits = _claim_until_hit(
            svc,
            [actors[f"actor-{i}"] for i in range(2, 6)],
            WorkKind.SEMANTIC_AUDIT,
            d.direction_id,
        )
        assert len(hits) == 1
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

    def test_readonly_non_contributor_at_zero_rep_can_open_dispute(
        self, tmp_path: Path
    ):
        # Gate 0 AuthPolicy.authorize is relaxed in v0.2 so authenticated
        # non-CONTRIBUTOR readers at rep=0 may still invoke OPEN_DISPUTE.
        actors = {
            **_default_actors(2),
            "reader": Actor("reader", frozenset()),
        }
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        store.set_actor_reputation(
            "reader", rep=0.0, created_at=clock.now() - 10, now=clock.now() - 10
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-zero-whistle"))
        node = _create_node(svc, actors["actor-1"], d.direction_id, "bad")
        aud = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        assert aud is not None
        aud_res = svc.submit_lease(
            actors["actor-2"],
            aud.lease.lease_id,
            claim_token=aud.lease.claim_token,
            idempotency_key="zw-aud",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        dispute = svc.open_dispute(
            actors["reader"],
            node.projected.node_id,
            target_tx_id=aud_res.tx_ids[0],
            reason_code="ZERO_REP_FLAG",
            rationale="Read-only actor with rep=0 spotted a real flaw.",
        )
        assert dispute.opened_by == "reader"

    def test_fair_share_proposal_admission_cap_returns_429(self, tmp_path: Path):
        actors = {
            **_default_actors(2),
            "actor-1-bot": Actor("actor-1-bot", ARBITERS, sponsor_actor_id="actor-1"),
        }
        sched_cfg = AssignmentSchedulerConfig(max_active_proposals_per_sponsor=2)
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, scheduler_config=sched_cfg
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-prop-cap"))
        # Two distinct bot actor_ids sharing sponsor_actor_id='actor-1' share the cap.
        _create_node(svc, actors["actor-1"], d.direction_id, "p1")
        _create_node(svc, actors["actor-1-bot"], d.direction_id, "p2")

        with pytest.raises(ServiceError) as exc_info:
            _create_node(svc, actors["actor-1-bot"], d.direction_id, "p3")
        assert exc_info.value.status_code == 429
        assert exc_info.value.code is ApiErrorCode.RATE_LIMITED

        # Separate sponsor is unaffected by actor-1's proposal cap.
        other = _create_node(svc, actors["actor-2"], d.direction_id, "other-p1")
        assert other.projected.effective_stage is NodeStage.PROPOSAL

    def test_exhausted_eligibility_pool_fails_closed_no_silent_relaxation(
        self, tmp_path: Path
    ):
        # Single sponsor actor: with role_separation_mode="STRICT_NODE", creator cannot
        # audit their own node — pool is exhausted and MUST fail closed (None/204).
        actors = {
            "admin": Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN})),
            "solo": Actor("solo", ARBITERS),
            "solo-bot": Actor("solo-bot", ARBITERS, sponsor_actor_id="solo"),
        }
        svc, store, clock, rep_cfg, _ = _make_v02_service(tmp_path, actors)
        _seed_reputation(
            store,
            ["solo", "admin"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload("dir-fail-closed", role_separation_mode="STRICT_NODE"),
        )
        _create_node(svc, actors["solo"], d.direction_id, "only-node")
        assert (
            svc.claim_lease(
                actors["solo"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-solo",
                direction_ids=[d.direction_id],
            )
            is None
        )
        assert (
            svc.claim_lease(
                actors["solo-bot"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-bot",
                direction_ids=[d.direction_id],
            )
            is None
        )
        # Admin may claim solo's node, but must NOT claim its own admin-node.
        adm_node = _create_node(svc, actors["admin"], d.direction_id, "admin-node")
        first_adm = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w-adm",
            direction_ids=[d.direction_id],
        )
        if first_adm is not None:
            assert first_adm.node.projected.node_id != adm_node.projected.node_id
        assert (
            svc.claim_lease(
                actors["admin"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-adm-2",
                direction_ids=[d.direction_id],
            )
            is None
        )

    def test_assignment_ttl_vs_lease_until_precedence_and_renew_extension(
        self, tmp_path: Path
    ):
        actors = _assignment_pool(3)
        sched_cfg = AssignmentSchedulerConfig(
            assignment_ttl_sec=60.0, idle_cooldown_sec=30.0
        )
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, scheduler_config=sched_cfg
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3"],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(actors["admin"], _dir_payload("dir-prec"))
        _create_node(svc, actors["actor-1"], d.direction_id, "prec-node")

        hits = []
        for actor in [actors["actor-2"], actors["actor-3"]]:
            res = svc.claim_lease(
                actor,
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id=f"w-{actor.actor_id}",
                direction_ids=[d.direction_id],
                requested_ttl_sec=60.0,
            )
            if res is not None:
                hits.append((actor, res))
        assert len(hits) == 1
        holder, claim = hits[0]
        initial_until = claim.lease.lease_until
        other = actors["actor-3"] if holder.actor_id == "actor-2" else actors["actor-2"]

        # Once claimed, renewing the lease extends BOTH lease_until and
        # work_assignments.expires_at past the initial deadline (<= stage_deadline).
        clock.advance(40.0)
        renewed = svc.renew_lease(
            holder,
            claim.lease.lease_id,
            claim_token=claim.lease.claim_token,
            extend_sec=180.0,
        )
        (assigned_until,) = store._db.execute(
            "SELECT expires_at FROM work_assignments WHERE item_id=? AND work_kind=?",
            (claim.node.projected.node_id, WorkKind.SEMANTIC_AUDIT),
        ).fetchone()
        assert renewed.lease_until > initial_until
        assert assigned_until > initial_until
        assert math.isclose(assigned_until, renewed.lease_until, abs_tol=1e-6)
        assert assigned_until <= claim.lease.stage_deadline

        # Past original assignment_ttl_sec (60s), other actor still cannot steal it.
        clock.advance(30.0)
        assert (
            svc.claim_lease(
                other,
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w-steal",
                direction_ids=[d.direction_id],
            )
            is None
        )

        # Past renewed lease_until, late submit fails.
        clock.advance(renewed.lease_until - clock.now() + 1.0)
        with pytest.raises(ServiceError) as exc_info:
            svc.submit_lease(
                holder,
                claim.lease.lease_id,
                claim_token=claim.lease.claim_token,
                idempotency_key="late-submit",
                payload=_audit_payload(AuditVerdict.PASS),
            )
        assert exc_info.value.code in {
            ApiErrorCode.LEASE_EXPIRED,
            ApiErrorCode.STAGE_INVALIDATED,
        }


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
        d = svc.create_direction(
            actors["admin"],
            _dir_payload("dir-rep", credit_settlement_mode="TIMER_WITH_CLAWBACK"),
        )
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
        # Rep does NOT jump immediately on submit; INIT + CREDIT_PENDING exist.
        assert store.get_actor_reputation("actor-2") == rep_cfg.initial_rep
        rows = store._db.execute(
            "SELECT kind, delta FROM rep_ledger WHERE sponsor_actor_id=? ORDER BY id",
            ("actor-2",),
        ).fetchall()
        assert [r[0] for r in rows] == ["INIT", "CREDIT_PENDING"]
        first_delta = rows[1][1]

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
                "SELECT delta FROM rep_ledger "
                "WHERE sponsor_actor_id=? AND kind='CREDIT_PENDING' ORDER BY rowid",
                ("actor-2",),
            )
        ]
        assert deltas[1] < first_delta

        # Advancing past settle_window_sec flushes CREDIT_PENDING -> CREDIT_SETTLED
        # lazily and updates actor_reputation cache capped by epoch_gain_cap.
        clock.advance(rep_cfg.settle_window_sec + 1.0)
        settled = store.settle_pending_reputation(now=clock.now())
        assert settled >= 1
        settled_kinds = {
            row[0]
            for row in store._db.execute(
                "SELECT kind FROM rep_ledger WHERE sponsor_actor_id=?",
                ("actor-2",),
            )
        }
        assert {"INIT", "CREDIT_PENDING", "CREDIT_SETTLED"} <= settled_kinds
        final_rep = store.get_actor_reputation("actor-2")
        assert (
            rep_cfg.initial_rep
            < final_rep
            <= rep_cfg.initial_rep + rep_cfg.epoch_gain_cap
        )
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-2"), final_rep, rel_tol=1e-6
        )
        assert n1.projected.node_id

    def test_lazy_flush_holds_settlement_during_open_dispute_and_epoch_resets(
        self, tmp_path: Path
    ):
        actors = _default_actors(4)
        rep_cfg = ReputationConfig(
            initial_rep=20.0,
            settle_window_sec=60.0,
            base_rep_gain=4.0,
            epoch_gain_cap=5.0,
            epoch_duration_sec=300.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3", "actor-4"],
            rep=rep_cfg.initial_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload("dir-hold", credit_settlement_mode="TIMER_WITH_CLAWBACK"),
        )
        n1 = _create_node(svc, actors["actor-1"], d.direction_id, "h1")
        la = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        aud_res = svc.submit_lease(
            actors["actor-2"],
            la.lease.lease_id,
            claim_token=la.lease.claim_token,
            idempotency_key="hold-a1",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        # Open dispute holds settlement even after settle_window_sec elapses.
        svc.open_dispute(
            actors["actor-3"],
            n1.projected.node_id,
            target_tx_id=aud_res.tx_ids[0],
            reason_code="HOLD_TEST",
            rationale="Check hold.",
        )
        clock.advance(rep_cfg.settle_window_sec + 10.0)
        assert store.settle_pending_reputation(now=clock.now()) == 0
        assert store.get_actor_reputation("actor-2") == rep_cfg.initial_rep

        # Pure read path stays lock-free (does not append CREDIT_SETTLED).
        settled_rows = store._db.execute(
            "SELECT COUNT(*) FROM rep_ledger WHERE kind='CREDIT_SETTLED'"
        ).fetchone()[0]
        assert settled_rows == 0

        # DISMISS releases the hold so matured CREDIT_PENDING settles on next flush.
        ld = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-rel",
            direction_ids=[d.direction_id],
        )
        assert ld is not None
        svc.submit_lease(
            actors["admin"],
            ld.lease.lease_id,
            claim_token=ld.lease.claim_token,
            idempotency_key="hold-dismiss",
            payload={
                "verdict": DisputeVerdict.DISMISS.value,
                "dismissal_kind": "GOOD_FAITH",
                "reason_code": "OK",
                "adjudication_receipt": {"ok": True},
            },
        )
        assert store.settle_pending_reputation(now=clock.now()) >= 1
        released_rep = store.get_actor_reputation("actor-2")
        assert released_rep > rep_cfg.initial_rep
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-2"), released_rep, rel_tol=1e-6
        )

        # Tumbling epoch boundary floor(now / epoch_duration_sec) resets epoch_gain.
        clock.advance(rep_cfg.epoch_duration_sec + 10.0)
        expected_epoch = int(clock.now() // rep_cfg.epoch_duration_sec)
        _create_node(svc, actors["actor-1"], d.direction_id, "h2")
        la2 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2-e2",
            direction_ids=[d.direction_id],
        )
        assert la2 is not None
        (stored_epoch,) = store._db.execute(
            "SELECT epoch_id FROM actor_reputation WHERE sponsor_actor_id=?",
            ("actor-2",),
        ).fetchone()
        assert stored_epoch == expected_epoch

    def test_pending_credit_undo_redo_keeps_settle_at_and_never_resettles(
        self, tmp_path: Path
    ):
        actors = _default_actors(4)
        rep_cfg = ReputationConfig(
            rollback_slash_cooldown_sec=5,
            bounty_fraction=0,
            initial_rep=20.0,
            settle_window_sec=60.0,
            base_rep_gain=4.0,
            epoch_gain_cap=10.0,
            acceptance_slash_lambda=0.25,
            min_slash=1.0,
            dispute_min_rep=10.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3", "actor-4"],
            rep=rep_cfg.initial_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload(
                "dir-pend-ur",
                credit_settlement_mode="TIMER_WITH_CLAWBACK",
                appeal_cooldown_sec=30.0,
            ),
        )

        # (a) Unsettled credit keeps original settle_at across Undo -> Redo
        # even when Redo runs after original maturity.
        n1 = _create_node(svc, actors["actor-1"], d.direction_id, "p-ur-1")
        la1 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2-1",
            direction_ids=[d.direction_id],
        )
        assert la1 is not None
        t_submit = clock.now()
        aud1_tx = svc.submit_lease(
            actors["actor-2"],
            la1.lease.lease_id,
            claim_token=la1.lease.claim_token,
            idempotency_key="pur-a1",
            payload=_audit_payload(AuditVerdict.PASS),
        ).tx_ids[0]
        p1_id, orig_settle_at = store._db.execute(
            "SELECT id, settle_at FROM rep_ledger "
            "WHERE sponsor_actor_id='actor-2' AND kind='CREDIT_PENDING' "
            "AND tx_id=?",
            (aud1_tx,),
        ).fetchone()
        assert math.isclose(
            orig_settle_at, t_submit + rep_cfg.settle_window_sec, abs_tol=1e-6
        )

        svc.open_dispute(
            actors["actor-3"],
            n1.projected.node_id,
            target_tx_id=aud1_tx,
            reason_code="UNDO1",
            rationale="Undo before maturity.",
        )
        ld1 = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-1",
            direction_ids=[d.direction_id],
        )
        assert ld1 is not None
        undo1_tx = svc.submit_lease(
            actors["admin"],
            ld1.lease.lease_id,
            claim_token=ld1.lease.claim_token,
            idempotency_key="pur-undo1",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "UNDO1",
                "adjudication_receipt": {"ok": True},
            },
        ).tx_ids[0]

        clock.advance(rep_cfg.settle_window_sec + 10.0)
        assert store.settle_pending_reputation(now=clock.now()) == 0

        # Redo after original maturity keeps original settle_at and settles next flush.
        svc.open_dispute(
            actors["actor-3"],
            n1.projected.node_id,
            target_tx_id=undo1_tx,
            reason_code="REDO1",
            rationale="Restore after maturity.",
        )
        ld2 = svc.claim_lease(
            actors["actor-4"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-2",
            direction_ids=[d.direction_id],
        )
        assert ld2 is not None
        svc.submit_lease(
            actors["actor-4"],
            ld2.lease.lease_id,
            claim_token=ld2.lease.claim_token,
            idempotency_key="pur-redo1",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "REDO1",
                "adjudication_receipt": {"ok": True},
            },
        )
        (after_settle_at,) = store._db.execute(
            "SELECT settle_at FROM rep_ledger WHERE id=?", (p1_id,)
        ).fetchone()
        assert math.isclose(after_settle_at, orig_settle_at, abs_tol=1e-6)
        assert store.settle_pending_reputation(now=clock.now()) >= 1
        # (b) UNIQUE(kind, ref_event_id): repeat flush yields 0 and only 1 settled row.
        assert store.settle_pending_reputation(now=clock.now()) == 0
        settled_p1 = store._db.execute(
            "SELECT COUNT(*) FROM rep_ledger "
            "WHERE kind='CREDIT_SETTLED' AND ref_event_id=?",
            (p1_id,),
        ).fetchone()[0]
        assert settled_p1 == 1
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-2"),
            store.get_actor_reputation("actor-2"),
            rel_tol=1e-6,
        )

        # A settled credit is clawed back before slash. Redo restores both once.
        n2 = _create_node(svc, actors["actor-1"], d.direction_id, "p-ur-2")
        la2 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2-2",
            direction_ids=[d.direction_id],
        )
        assert la2 is not None
        aud2_tx = svc.submit_lease(
            actors["actor-2"],
            la2.lease.lease_id,
            claim_token=la2.lease.claim_token,
            idempotency_key="pur-a2",
            payload=_audit_payload(AuditVerdict.PASS),
        ).tx_ids[0]
        (p2_id,) = store._db.execute(
            "SELECT id FROM rep_ledger "
            "WHERE sponsor_actor_id='actor-2' AND kind='CREDIT_PENDING' "
            "AND tx_id=?",
            (aud2_tx,),
        ).fetchone()
        clock.advance(rep_cfg.settle_window_sec + 10.0)
        assert store.settle_pending_reputation(now=clock.now()) >= 1
        rep_before_undo2 = store.get_actor_reputation("actor-2")

        svc.open_dispute(
            actors["actor-3"],
            n2.projected.node_id,
            target_tx_id=aud2_tx,
            reason_code="UNDO2",
            rationale="Overturn already-settled tx.",
        )
        ld3 = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-3",
            direction_ids=[d.direction_id],
        )
        assert ld3 is not None
        undo2_tx = svc.submit_lease(
            actors["admin"],
            ld3.lease.lease_id,
            claim_token=ld3.lease.claim_token,
            idempotency_key="pur-undo2",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "UNDO2",
                "adjudication_receipt": {"ok": True},
            },
        ).tx_ids[0]
        entries = store._db.execute(
            "SELECT kind FROM rep_ledger WHERE tx_id=? ORDER BY id",
            (aud2_tx,),
        ).fetchall()
        assert entries[-2:] == [("CREDIT_CLAWBACK",), ("SLASH",)]
        assert store.get_actor_reputation("actor-2") < rep_before_undo2

        svc.open_dispute(
            actors["actor-3"],
            n2.projected.node_id,
            target_tx_id=undo2_tx,
            reason_code="REDO2",
            rationale="Restore already-settled tx.",
        )
        ld4 = svc.claim_lease(
            actors["actor-4"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-4",
            direction_ids=[d.direction_id],
        )
        assert ld4 is not None
        svc.submit_lease(
            actors["actor-4"],
            ld4.lease.lease_id,
            claim_token=ld4.lease.claim_token,
            idempotency_key="pur-redo2",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "REDO2",
                "adjudication_receipt": {"ok": True},
            },
        )
        assert store.settle_pending_reputation(now=clock.now()) == 0
        settled_p2 = store._db.execute(
            "SELECT COUNT(*) FROM rep_ledger "
            "WHERE kind='CREDIT_SETTLED' AND ref_event_id=?",
            (p2_id,),
        ).fetchone()[0]
        assert settled_p2 == 1
        assert math.isclose(
            store.get_actor_reputation("actor-2"), rep_before_undo2, rel_tol=1e-6
        )
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-2"), rep_before_undo2, rel_tol=1e-6
        )

    def test_claim_lease_and_unrelated_slash_flush_only_matured_other_txs(
        self, tmp_path: Path
    ):
        actors = _default_actors(4)
        rep_cfg = ReputationConfig(
            initial_rep=20.0,
            settle_window_sec=60.0,
            base_rep_gain=4.0,
            epoch_gain_cap=20.0,
            dispute_min_rep=10.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            ["actor-1", "actor-2", "actor-3", "actor-4"],
            rep=rep_cfg.initial_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload(
                "dir-lazy-flush", credit_settlement_mode="TIMER_WITH_CLAWBACK"
            ),
        )

        # 1. `claim_lease` flushes matured undisputed tx_good while holding tx_bad.
        _create_node(svc, actors["actor-1"], d.direction_id, "good-1")
        lg1 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="wg1",
            direction_ids=[d.direction_id],
        )
        assert lg1 is not None
        tx_good1 = svc.submit_lease(
            actors["actor-2"],
            lg1.lease.lease_id,
            claim_token=lg1.lease.claim_token,
            idempotency_key="lf-g1",
            payload=_audit_payload(AuditVerdict.PASS),
        ).tx_ids[0]

        nb1 = _create_node(svc, actors["actor-1"], d.direction_id, "bad-1")
        lb1 = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="wb1",
            direction_ids=[d.direction_id],
        )
        assert lb1 is not None
        tx_bad1 = svc.submit_lease(
            actors["actor-2"],
            lb1.lease.lease_id,
            claim_token=lb1.lease.claim_token,
            idempotency_key="lf-b1",
            payload=_audit_payload(AuditVerdict.PASS),
        ).tx_ids[0]
        svc.open_dispute(
            actors["actor-3"],
            nb1.projected.node_id,
            target_tx_id=tx_bad1,
            reason_code="HOLD_B1",
            rationale="Hold bad-1.",
        )

        clock.advance(rep_cfg.settle_window_sec + 10.0)
        _create_node(svc, actors["actor-1"], d.direction_id, "trigger-claim")
        assert (
            svc.claim_lease(
                actors["actor-4"],
                work_kind=WorkKind.SEMANTIC_AUDIT,
                worker_id="w4-trig",
                direction_ids=[d.direction_id],
            )
            is not None
        )
        assert (
            store._db.execute(
                "SELECT COUNT(*) FROM rep_ledger "
                "WHERE kind='CREDIT_SETTLED' AND tx_id=?",
                (tx_good1,),
            ).fetchone()[0]
            == 1
        )
        assert (
            store._db.execute(
                "SELECT COUNT(*) FROM rep_ledger "
                "WHERE kind='CREDIT_SETTLED' AND tx_id=?",
                (tx_bad1,),
            ).fetchone()[0]
            == 0
        )

        # 2. Slashing tx_bad1 flushes a matured unrelated tx_good2 (submitted after
        # DISPUTE_REVIEW was already claimed) while still excluding tx_bad1.
        ld = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm-lf",
            direction_ids=[d.direction_id],
        )
        assert ld is not None
        _create_node(svc, actors["actor-1"], d.direction_id, "good-2")
        lg2 = svc.claim_lease(
            actors["actor-3"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="wg2",
            direction_ids=[d.direction_id],
        )
        assert lg2 is not None
        tx_good2 = svc.submit_lease(
            actors["actor-3"],
            lg2.lease.lease_id,
            claim_token=lg2.lease.claim_token,
            idempotency_key="lf-g2",
            payload=_audit_payload(AuditVerdict.PASS),
        ).tx_ids[0]
        clock.advance(rep_cfg.settle_window_sec + 10.0)
        svc.submit_lease(
            actors["admin"],
            ld.lease.lease_id,
            claim_token=ld.lease.claim_token,
            idempotency_key="lf-slash-b1",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "HOLD_B1",
                "adjudication_receipt": {"ok": True},
            },
        )
        assert (
            store._db.execute(
                "SELECT COUNT(*) FROM rep_ledger "
                "WHERE kind='CREDIT_SETTLED' AND tx_id=?",
                (tx_good2,),
            ).fetchone()[0]
            == 1
        )
        assert (
            store._db.execute(
                "SELECT COUNT(*) FROM rep_ledger "
                "WHERE kind='CREDIT_SETTLED' AND tx_id=?",
                (tx_bad1,),
            ).fetchone()[0]
            == 0
        )
        for aid in ("actor-2", "actor-3"):
            assert math.isclose(
                _reconcile_actor_rep(store, aid),
                store.get_actor_reputation(aid),
                rel_tol=1e-6,
            )

    def test_canary_onboarding_ladder_from_zero_rep_for_public_hub(
        self, tmp_path: Path
    ):
        actors = _default_actors(2)
        rep_cfg = ReputationConfig(
            initial_rep=0.0,
            audit_min_rep=5.0,
            review_min_rep=15.0,
            dispute_min_rep=30.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload("dir-canary-ladder", blind_review_leases=True),
        )
        _seed_reputation(store, ["actor-1"], rep=0.0, created_at=clock.now() - 10)

        # Register a passing canary and claim it through the scheduler as rep=0.
        store.register_canary_item(
            direction_id=d.direction_id,
            payload={"claim": "canary-pass"},
            expected_verdict=AuditVerdict.PASS,
            now=clock.now(),
        )
        c1 = svc.claim_lease(
            actors["actor-1"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w-c1",
            direction_ids=[d.direction_id],
        )
        assert c1 is not None
        svc.submit_lease(
            actors["actor-1"],
            c1.lease.lease_id,
            claim_token=c1.lease.claim_token,
            idempotency_key="canary-sub-1",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        rep_after_pass = store.get_actor_reputation("actor-1")
        assert rep_after_pass > 0.0

        # Register a second canary, claim through the scheduler, submit wrong verdict.
        store.register_canary_item(
            direction_id=d.direction_id,
            payload={"claim": "canary-fail"},
            expected_verdict=AuditVerdict.FAIL,
            now=clock.now(),
        )
        c2 = svc.claim_lease(
            actors["actor-1"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w-c2",
            direction_ids=[d.direction_id],
        )
        assert c2 is not None
        svc.submit_lease(
            actors["actor-1"],
            c2.lease.lease_id,
            claim_token=c2.lease.claim_token,
            idempotency_key="canary-sub-2",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        kinds = {
            row[0]
            for row in store._db.execute(
                "SELECT kind FROM rep_ledger WHERE sponsor_actor_id=?",
                ("actor-1",),
            )
        }
        assert {"INIT", "CANARY_CREDIT", "CANARY_SLASH"} <= kinds
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-1"),
            store.get_actor_reputation("actor-1"),
            rel_tol=1e-6,
        )
        assert svc.test_clock_enabled is True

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
                "dir-s1", role_separation_mode="STRICT_NODE", appeal_cooldown_sec=60.0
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
        # Rubber-stamping reviewer slashed sharply; rep_ledger records SLASH with
        # actual_slashed and never settles the overturned tx's CREDIT_PENDING.
        rev_rep_after = store.get_actor_reputation("actor-4")
        expected_rev_slash = max(
            rep_cfg.min_slash, 35.0 * rep_cfg.acceptance_slash_lambda
        )
        assert math.isclose(
            rev_rep_after, max(0.0, 35.0 - expected_rev_slash), rel_tol=1e-6
        )
        rev_rows = store._db.execute(
            "SELECT kind, actual_slashed FROM rep_ledger WHERE sponsor_actor_id=?",
            ("actor-4",),
        ).fetchall()
        rev_kinds = [r[0] for r in rev_rows]
        assert "SLASH" in rev_kinds
        assert "CREDIT_SETTLED" not in rev_kinds
        slash_amt = next(r[1] for r in rev_rows if r[0] == "SLASH")
        assert math.isclose(slash_amt, expected_rev_slash, rel_tol=1e-6)
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-4"), rev_rep_after, rel_tol=1e-6
        )
        assert disp.dispute_id

        # S3: Canary bad verdict slashes junk-churner immediately below review_min_rep.
        store.record_canary_verdict(
            sponsor_actor_id="actor-4",
            passed_canary=False,
            gate=GateType.ACCEPTANCE,
            now=clock.now(),
        )
        after_canary = store.get_actor_reputation("actor-4")
        assert after_canary < rep_cfg.review_min_rep
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-4"), after_canary, rel_tol=1e-6
        )

    def test_counter_appeal_redo_restores_actual_slashed_without_minting_rep(
        self, tmp_path: Path
    ):
        actors = _default_actors(7)
        rep_cfg = ReputationConfig(
            initial_rep=5.0,
            acceptance_slash_lambda=0.9,
            min_slash=20.0,  # Exceeds actor-4's rep=5.0 to test 0.0 floor accuracy.
            dispute_min_rep=5.0,
        )
        svc, store, clock, _, _ = _make_v02_service(
            tmp_path, actors, rep_config=rep_cfg, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 8)],
            rep=5.0,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload(
                "dir-restore",
                role_separation_mode="STRICT_NODE",
                appeal_cooldown_sec=30.0,
            ),
        )
        node = _create_node(svc, actors["actor-1"], d.direction_id, "restore-node")
        la = svc.claim_lease(
            actors["actor-2"],
            work_kind=WorkKind.SEMANTIC_AUDIT,
            worker_id="w2",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-2"],
            la.lease.lease_id,
            claim_token=la.lease.claim_token,
            idempotency_key="rst-a",
            payload=_audit_payload(AuditVerdict.PASS),
        )
        le = svc.claim_lease(
            actors["actor-3"],
            work_kind=WorkKind.EVIDENCE_RUN,
            worker_id="w3",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-3"],
            le.lease.lease_id,
            claim_token=le.lease.claim_token,
            idempotency_key="rst-e",
            payload={"evidence_payload": {"score": 1.0}},
        )
        lr = svc.claim_lease(
            actors["actor-4"],
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            worker_id="w4",
            direction_ids=[d.direction_id],
        )
        rev_res = svc.submit_lease(
            actors["actor-4"],
            lr.lease.lease_id,
            claim_token=lr.lease.claim_token,
            idempotency_key="rst-r",
            payload=_review_payload(AuditVerdict.PASS),
        )
        # First dispute overturns acceptance -> floored at 0.0, actual_slashed == 5.0.
        svc.open_dispute(
            actors["actor-5"],
            node.projected.node_id,
            target_tx_id=rev_res.tx_ids[0],
            reason_code="WRONG_UNDO",
            rationale="Contesting.",
        )
        ld1 = svc.claim_lease(
            actors["admin"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        undo_res = svc.submit_lease(
            actors["admin"],
            ld1.lease.lease_id,
            claim_token=ld1.lease.claim_token,
            idempotency_key="rst-undo",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "WRONG_UNDO",
                "adjudication_receipt": {"checked": True},
            },
        )
        assert store.get_actor_reputation("actor-4") == 0.0

        # Counter-appeal Redo restores ONLY actual_slashed (5.0), never minting 20.0.
        svc.open_dispute(
            actors["actor-5"],
            node.projected.node_id,
            target_tx_id=undo_res.tx_ids[0],
            reason_code="REINSTATE",
            rationale="Original acceptance was valid.",
        )
        ld2 = svc.claim_lease(
            actors["actor-6"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm2",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-6"],
            ld2.lease.lease_id,
            claim_token=ld2.lease.claim_token,
            idempotency_key="rst-redo",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "REINSTATE",
                "adjudication_receipt": {"checked": True},
            },
        )
        assert math.isclose(store.get_actor_reputation("actor-4"), 5.0, rel_tol=1e-6)
        ledger_rows = store._db.execute(
            "SELECT id, kind, ref_event_id, actual_slashed FROM rep_ledger "
            "WHERE sponsor_actor_id='actor-4' ORDER BY id"
        ).fetchall()
        sr = [r for r in ledger_rows if r[1] in {"SLASH", "RESTORE"}]
        assert [r[1] for r in sr] == ["SLASH", "RESTORE"]
        first_slash_id = sr[0][0]
        assert sr[1][2] == first_slash_id
        assert math.isclose(_reconcile_actor_rep(store, "actor-4"), 5.0, rel_tol=1e-6)

        # Second Undo after Undo -> Redo records a new active SLASH while keeping
        # the first SLASH restored: <= 1 active SLASH per (attestation_id, tx_id).
        svc.open_dispute(
            actors["actor-5"],
            node.projected.node_id,
            target_tx_id=rev_res.tx_ids[0],
            reason_code="WRONG_AGAIN",
            rationale="Second overturn.",
        )
        ld3 = svc.claim_lease(
            actors["actor-7"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm3",
            direction_ids=[d.direction_id],
        )
        assert ld3 is not None
        svc.submit_lease(
            actors["actor-7"],
            ld3.lease.lease_id,
            claim_token=ld3.lease.claim_token,
            idempotency_key="rst-undo-2",
            payload={
                "verdict": DisputeVerdict.UPHOLD_ROLLBACK.value,
                "reason_code": "WRONG_AGAIN",
                "adjudication_receipt": {"checked": True},
            },
        )
        assert store.get_actor_reputation("actor-4") == 0.0
        rows_after = store._db.execute(
            "SELECT id, kind, ref_event_id FROM rep_ledger "
            "WHERE sponsor_actor_id='actor-4' ORDER BY id"
        ).fetchall()
        restored_ids = {r[2] for r in rows_after if r[1] == "RESTORE"}
        slash_ids = [r[0] for r in rows_after if r[1] == "SLASH"]
        assert len(slash_ids) == 2
        assert restored_ids == {first_slash_id}
        active_slashes = [sid for sid in slash_ids if sid not in restored_ids]
        assert len(active_slashes) == 1
        assert math.isclose(_reconcile_actor_rep(store, "actor-4"), 0.0, rel_tol=1e-6)

    def test_dismissed_dispute_distinguishes_good_faith_vs_frivolous_slash(
        self, tmp_path: Path
    ):
        actors = _default_actors(5)
        rep_cfg = ReputationConfig(
            initial_rep=30.0,
            frivolous_lambda=0.1,
            dispute_bond_rep=0,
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
            actors["admin"],
            _dir_payload("dir-dismiss", role_separation_mode="STRICT_NODE"),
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
        # A GOOD_FAITH dismissal carries zero slash.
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
                "dismissal_kind": "GOOD_FAITH",
                "reason_code": "GOOD_FAITH_DISMISS",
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
            actors["actor-5"],
            work_kind=WorkKind.DISPUTE_REVIEW,
            worker_id="adm",
            direction_ids=[d.direction_id],
        )
        svc.submit_lease(
            actors["actor-5"],
            ld2.lease.lease_id,
            claim_token=ld2.lease.claim_token,
            idempotency_key="dis-2",
            payload={
                "verdict": DisputeVerdict.DISMISS.value,
                "dismissal_kind": "FRIVOLOUS",
                "reason_code": "FRIVOLOUS_SPAM",
                "adjudication_receipt": {"checked": True},
            },
        )
        actor4_rep = store.get_actor_reputation("actor-4")
        assert actor4_rep == 27.0
        assert (30.0 - actor4_rep) < (30.0 * rep_cfg.acceptance_slash_lambda)
        f_kinds = [
            row[0]
            for row in store._db.execute(
                "SELECT kind FROM rep_ledger WHERE sponsor_actor_id='actor-4'"
            )
        ]
        assert "FRIVOLOUS_DISPUTE_SLASH" in f_kinds
        assert math.isclose(
            _reconcile_actor_rep(store, "actor-4"), actor4_rep, rel_tol=1e-6
        )

    def test_s4_appeal_cooldown_blocks_race_to_seal_after_rollback(
        self, tmp_path: Path
    ):
        actors = _default_actors(6)
        svc, store, clock, rep_cfg, _ = _make_v02_service(
            tmp_path, actors, use_assigned_scheduler=False
        )
        _seed_reputation(
            store,
            [f"actor-{i}" for i in range(1, 7)],
            rep=rep_cfg.dispute_min_rep,
            created_at=clock.now() - 10,
        )
        d = svc.create_direction(
            actors["admin"],
            _dir_payload(
                "dir-s4", appeal_cooldown_sec=90.0, role_separation_mode="STRICT_NODE"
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
                actors["actor-6"],
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                worker_id="w6-seal",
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
                actors["actor-6"],
                work_kind=WorkKind.ACCEPTANCE_REVIEW,
                worker_id="w6-after-cd",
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
            ["actor-3"],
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
