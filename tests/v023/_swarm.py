"""HTTP drivers and core-replay helpers shared by the v0.2.3 (§13) tests."""

from __future__ import annotations

from dataclasses import fields
from uuid import uuid4

from avgrs.core.projection import project
from avgrs.server import ServerConfig, create_app
from avgrs.service import (
    Actor,
    ActorRole,
    AssignedLeaseScheduler,
    AssignmentSchedulerConfig,
    AvgrsService,
    BearerTokenAuthPolicy,
    BroadcasterEventSink,
    EarliestDeadlineLeaseScheduler,
    GateRegistry,
    InMemoryRateLimiter,
    LocalFsBlobStore,
    QuorumEvidenceGate,
    ReputationConfig,
    ReviewerLeaseAcceptanceGate,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    TestClock,
)

AUDIT = "SEMANTIC_AUDIT"
RUN = "EVIDENCE_RUN"
VOTE = "ACCEPTANCE_REVIEW"
ATTRIBUTION = "ATTRIBUTION_REVIEW"
ARBITRATE = "DISPUTE_REVIEW"
REPIN = "REPIN_REVIEW"
ROLLBACK = "UPHOLD_ROLLBACK"
KILL = "UPHOLD_KILL"

EMPIRICAL = "EMPIRICAL_FAILURE"
HYP = "HYPOTHESIS_INVALID"
EV = "EVIDENCE_INVALID"
BOTH = "HYPOTHESIS_AND_EVIDENCE_INVALID"
UNDETERMINED = "UNDETERMINED"

ROLES = frozenset(
    {
        ActorRole.CONTRIBUTOR,
        ActorRole.AUDITOR,
        ActorRole.EVIDENCER,
        ActorRole.REVIEWER,
        "DISPUTE_ARBITER",
    }
)

DEFAULT_WORKERS = (
    "author",
    "auditor",
    "runner",
    "replica",
    "replica2",
    "first",
    "second",
    "third",
    "challenger",
    "other",
    "judge",
    "appeal",
    "fresh",
)


def direction_body(direction="lab", **options):
    return {
        "direction_id": direction,
        "title": "v0.2.3 hardening trials",
        "hypothesis_schema": {"type": "object", "required": ["claim"]},
        "verification_rubric": "Validate the claim against the rubric.",
        "execution_profile": {
            "runner_type": "trials",
            "input_slots": [],
            "output_slots": [],
            "evidence_schema": {
                "type": "object",
                "required": ["primary_score"],
                "properties": {"primary_score": {"type": "number"}},
            },
        },
        "indexed_metrics": {
            "primary_score": {"pointer": "/primary_score", "order": "desc"}
        },
        "acceptance_criteria": {"mode": "REVIEWER_LEASE"},
        "stage_ttls": {"proposal_sec": 600, "verified_sec": 600, "evidenced_sec": 600},
        **options,
    }


def reputation_config(**options):
    missing = options.keys() - {f.name for f in fields(ReputationConfig)}
    assert not missing, f"ReputationConfig missing §13 fields: {sorted(missing)}"
    return ReputationConfig(**options)


def scheduler_config(**options):
    missing = options.keys() - {f.name for f in fields(AssignmentSchedulerConfig)}
    assert not missing, (
        f"AssignmentSchedulerConfig missing §13 fields: {sorted(missing)}"
    )
    return AssignmentSchedulerConfig(**options)


class Swarm:
    def __init__(
        self,
        root,
        stack,
        *,
        mcp=False,
        assigned=False,
        reputation=None,
        workers=None,
        scheduler=None,
        deterministic_verifiers=None,
    ):
        self.workers = tuple(workers) if workers is not None else DEFAULT_WORKERS
        self.cfg = reputation_config(
            **{
                "settle_window_sec": 10,
                "epoch_duration_sec": 100,
                "base_rep_gain": 2,
                **(reputation or {}),
            }
        )
        self.sched_cfg = scheduler_config(**(scheduler or {}))
        self.db_path = root / f"{uuid4()}.sqlite3"
        self.store = SqliteStateStore(str(self.db_path))
        self.db = self.store._db
        stack.callback(self.db.close)
        self.clock = TestClock(10000.0, state_store=self.store)
        self.actors = {name: Actor(name, ROLES) for name in self.workers}
        self.actors.update(
            {
                f"{name}-pat": Actor(f"{name}-pat", ROLES, sponsor_actor_id=name)
                for name in self.workers
            }
        )
        self.actors.update(
            admin=Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN})),
            local=Actor("local", admin_direction_ids=frozenset({"lab"})),
            reader=Actor("reader"),
        )
        for name in self.workers:
            self.seed(name, 40)
        self.seed("reader", 0)
        sched = (
            AssignedLeaseScheduler(
                config=self.sched_cfg,
                rep_config=self.cfg,
                server_secret=b"v023-scheduler-test-key",
            )
            if assigned
            else EarliestDeadlineLeaseScheduler()
        )
        self.auth = BearerTokenAuthPolicy(
            tokens=self.actors,
            rate_limiter=InMemoryRateLimiter(capacity=500, refill_per_sec=10),
        )
        service_kwargs = dict(
            state_store=self.store,
            blob_store=LocalFsBlobStore(str(root / "blobs"), clock=self.clock),
            auth_policy=self.auth,
            gates=GateRegistry(
                SingleAuditorSemanticGate(),
                QuorumEvidenceGate(),
                ReviewerLeaseAcceptanceGate(),
                SingleArbiterDisputeGate(),
            ),
            clock=self.clock,
            lease_scheduler=sched,
            event_sink=BroadcasterEventSink(),
            auto_approve_directions=True,
            enable_test_clock=True,
            reputation_config=self.cfg,
            scheduler_config=self.sched_cfg,
        )
        if deterministic_verifiers is not None:
            service_kwargs["deterministic_verifiers"] = deterministic_verifiers
        self.service = AvgrsService(**service_kwargs)
        self.app = create_app(
            self.service, config=ServerConfig(enable_mcp=mcp, enable_test_clock=True)
        )

    def add_sponsor(self, name: str, rep: float = 40.0) -> None:
        """Dynamically add a new sponsor to Direction membership + reputation."""
        actor = Actor(name, ROLES)
        pat = Actor(f"{name}-pat", ROLES, sponsor_actor_id=name)
        self.actors[name] = actor
        self.actors[f"{name}-pat"] = pat
        self.auth._tokens[name] = actor
        self.auth._tokens[f"{name}-pat"] = pat
        self.seed(name, rep)

    def remove_sponsor(self, name: str) -> None:
        """Remove a temporary helper sponsor from Direction membership + reputation."""
        for key in (name, f"{name}-pat"):
            self.actors.pop(key, None)
            self.auth._tokens.pop(key, None)
        self.db.execute(
            "DELETE FROM actor_reputation WHERE sponsor_actor_id=?", (name,)
        )
        self.db.commit()

    def seed(self, actor: str, rep: float) -> None:
        now = self.clock.now()
        self.store.set_actor_reputation(actor, rep=rep, created_at=now, now=now)

    def rep(self, actor: str) -> float | None:
        return self.store.get_actor_reputation(actor)

    def rep_events(self, *, rule=None, reason=None, actor=None, node=None):
        cur = self.db.execute(
            "SELECT * FROM rep_events ORDER BY created_at ASC, commit_seq ASC"
        )
        names = [c[0] for c in cur.description]
        return [
            row
            for values in cur
            if (row := dict(zip(names, values, strict=True)))
            and (rule is None or row["rule"] == rule)
            and (reason is None or row["reason"] == reason)
            and (actor is None or row["sponsor_actor_id"] == actor)
            and (node is None or row["node_id"] == node)
        ]

    def flush(self, seconds: float = 0) -> None:
        if seconds:
            self.clock.advance(seconds)
        self.store.settle_pending_reputation(now=self.clock.now())

    def project_core(self, nid: str, *, now: float | None = None):
        """Replay stored node events directly through unchanged `avgrs.core`."""
        events = self.store.get_node_events(nid)
        view = self.store.get_node(nid, now=self.clock.now())
        direction = self.store.get_direction(view.projected.direction_id)
        return events, project(
            events, direction.policy(), self.clock.now() if now is None else now
        )

    def request(self, method, path, actor=None, body=None, *, status=200, key=None):
        headers = {"Authorization": f"Bearer {actor}"} if actor else {}
        if key:
            headers["Idempotency-Key"] = key
        res = self.client.request(method, "/api/v1" + path, headers=headers, json=body)
        assert res.status_code == status, (
            method,
            path,
            actor,
            res.status_code,
            res.text,
        )
        if status == 204:
            assert not res.content
            return None
        data = res.json()
        if status >= 400:
            assert data["error"]["code"]
        return data

    def get(self, path, actor=None, **kwargs):
        return self.request("GET", path, actor, **kwargs)

    def direction(self, direction="lab", *, status=201, **options):
        return self.request(
            "POST",
            "/directions",
            "admin",
            direction_body(direction, **options),
            status=status,
        )

    def propose(
        self, actor="author", parent=None, direction="lab", payload=None, **extra
    ):
        parents = (
            []
            if parent is None
            else [
                {
                    "parent_node_id": parent["node_id"],
                    "parent_tx_id": parent["head_tx_id"],
                }
            ]
        )
        body = {
            "lineage_kind": "EXPLOIT" if parents else "NOVEL",
            "parents": parents,
            "payload": payload if payload is not None else {"claim": uuid4().hex},
            **extra,
        }
        return self.request(
            "POST", f"/directions/{direction}/nodes", actor, body, status=201
        )["node_id"]

    def node(self, nid: str):
        return self.get(f"/nodes/{nid}", "admin")

    def claim(self, actor, kind, *, status=200, direction="lab"):
        return self.request(
            "POST",
            "/leases/claim",
            actor,
            {"work_kind": kind, "worker_id": actor, "direction_ids": [direction]},
            status=status,
        )

    def submit(self, actor, lease, *, status=200, key=None, **body):
        return self.request(
            "POST",
            f"/leases/{lease['lease_id']}/submit",
            actor,
            {"claim_token": lease["claim_token"], **body},
            status=status,
            key=key or uuid4().hex,
        )

    def release(
        self,
        actor,
        lease,
        *,
        reason="transient_error",
        retry_after_sec=None,
        status=200,
    ):
        body = {"claim_token": lease["claim_token"], "reason": reason}
        if retry_after_sec is not None:
            body["retry_after_sec"] = retry_after_sec
        return self.request(
            "POST",
            f"/leases/{lease['lease_id']}/release",
            actor,
            body,
            status=status,
        )

    def audit(self, actor="auditor", verdict="PASS", receipt=None, **extra):
        return self.submit(
            actor,
            self.claim(actor, AUDIT),
            verdict=verdict,
            rubric_receipt={} if receipt is None else receipt,
            reason_code="RUBRIC",
            **extra,
        )

    def evidence(self, actor="runner", score=1, **extra):
        return self.submit(
            actor,
            self.claim(actor, RUN),
            evidence_payload={"primary_score": score},
            **extra,
        )

    def vote(self, actor="first", verdict="PASS", receipt=None, **kwargs):
        if verdict == "FAIL" and "rejection_scope" not in kwargs:
            kwargs["rejection_scope"] = EMPIRICAL
        return self.submit(
            actor,
            self.claim(actor, VOTE),
            verdict=verdict,
            review_receipt={} if receipt is None else receipt,
            reason_code="TEST",
            **kwargs,
        )

    def attribute(
        self, actor, scope, *, indices=None, receipt=None, status=200, lease=None
    ):
        active = lease or self.claim(actor, ATTRIBUTION)
        body = {
            "rejection_scope": scope,
            "review_receipt": {} if receipt is None else receipt,
            "reason_code": "ATTRIBUTION",
        }
        if indices is not None:
            body["fault_attestation_indices"] = indices
        return self.submit(actor, active, status=status, **body)

    def evidenced(self, **proposal):
        nid = self.propose(**proposal)
        self.audit()
        self.evidence()
        assert self.node(nid)["effective_stage"] == "EVIDENCED"
        return nid

    def accepted(self, **proposal):
        nid = self.evidenced(**proposal)
        assert self.vote()["effective_stage"] == "ACCEPTED"
        return nid

    def dispute(self, nid, actor="challenger", target=None, *, status=201):
        return self.request(
            "POST",
            f"/nodes/{nid}/disputes",
            actor,
            {
                "target_tx_id": target or self.node(nid)["head_tx_id"],
                "reason_code": "RECHECK",
                "rationale": "Review the receipt.",
            },
            status=status,
        )

    def decide(self, verdict=ROLLBACK, actor="judge", **kwargs):
        return self.submit(
            actor,
            self.claim(actor, ARBITRATE),
            verdict=verdict,
            reason_code="RECHECK",
            adjudication_receipt={},
            **kwargs,
        )

    def overturn(
        self, nid, target=None, *, actor="challenger", judge="judge", verdict=ROLLBACK
    ):
        self.dispute(nid, actor, target)
        result = self.decide(verdict, judge)
        assert result["dispute_status"] == verdict.replace("UPHOLD", "UPHELD")
        return result["tx_ids"][0]

    def scheduler_snapshot(self):
        return self.get("/admin/scheduler", "admin")

    def work_progress(self, *, item_id=None, work_kind=None):
        snap = self.scheduler_snapshot()
        assert "work_progress" in snap, (
            "AdminSchedulerResponse missing v0.2.3 work_progress"
        )
        return [
            row
            for row in snap["work_progress"]
            if (item_id is None or row["item_id"] == item_id)
            and (work_kind is None or row["work_kind"] == work_kind)
        ]
