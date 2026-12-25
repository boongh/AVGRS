"""HTTP drivers shared by the §11 tests. Each test controls its own clock."""

from dataclasses import fields
from uuid import uuid4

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
ARBITRATE = "DISPUTE_REVIEW"
ROLLBACK = "UPHOLD_ROLLBACK"
KILL = "UPHOLD_KILL"
ROLES = frozenset(
    {
        ActorRole.CONTRIBUTOR,
        ActorRole.AUDITOR,
        ActorRole.EVIDENCER,
        ActorRole.REVIEWER,
        "DISPUTE_ARBITER",
    }
)
WORKERS = (
    "author",
    "auditor",
    "runner",
    "replica",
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
        "title": "Replicated trials",
        "hypothesis_schema": {"type": "object", "required": ["claim"]},
        "verification_rubric": "Validate the claim.",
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
    assert not missing, f"ReputationConfig missing §11 fields: {sorted(missing)}"
    return ReputationConfig(**options)


class Swarm:
    def __init__(self, root, stack, mcp, assigned, reputation):
        self.cfg = reputation_config(
            **{
                "settle_window_sec": 10,
                "epoch_duration_sec": 100,
                "base_rep_gain": 2,
                **reputation,
            }
        )
        self.store = SqliteStateStore(str(root / f"{uuid4()}.sqlite3"))
        self.db = self.store._db
        stack.callback(self.db.close)
        self.clock = TestClock(10000.0, state_store=self.store)
        actors = {name: Actor(name, ROLES) for name in WORKERS}
        actors.update(
            {
                f"{name}-pat": Actor(f"{name}-pat", ROLES, sponsor_actor_id=name)
                for name in WORKERS
            }
        )
        actors.update(
            admin=Actor("admin", frozenset({ActorRole.SYSTEM_ADMIN})),
            local=Actor("local", admin_direction_ids=frozenset({"lab"})),
            reader=Actor("reader"),
        )
        for name in WORKERS:
            self.seed(name, 40)
        self.seed("reader", 0)
        scheduling = AssignmentSchedulerConfig()
        scheduler = (
            AssignedLeaseScheduler(
                config=scheduling,
                rep_config=self.cfg,
                server_secret=b"v021-scheduler-test-key",
            )
            if assigned
            else EarliestDeadlineLeaseScheduler()
        )
        service = AvgrsService(
            state_store=self.store,
            blob_store=LocalFsBlobStore(str(root / "blobs"), clock=self.clock),
            auth_policy=BearerTokenAuthPolicy(
                tokens=actors,
                rate_limiter=InMemoryRateLimiter(capacity=500, refill_per_sec=10),
            ),
            gates=GateRegistry(
                SingleAuditorSemanticGate(),
                QuorumEvidenceGate(),
                ReviewerLeaseAcceptanceGate(),
                SingleArbiterDisputeGate(),
            ),
            clock=self.clock,
            lease_scheduler=scheduler,
            event_sink=BroadcasterEventSink(),
            auto_approve_directions=True,
            enable_test_clock=True,
            reputation_config=self.cfg,
            scheduler_config=scheduling,
        )
        self.app = create_app(
            service, config=ServerConfig(enable_mcp=mcp, enable_test_clock=True)
        )

    def seed(self, actor, rep):
        now = self.clock.now()
        self.store.set_actor_reputation(actor, rep=rep, created_at=now, now=now)

    def rep(self, actor):
        return self.store.get_actor_reputation(actor)

    def ledger(self, kind=None, actor=None, node=None):
        cur = self.db.execute(
            "SELECT * FROM rep_events ORDER BY created_at ASC, commit_seq ASC"
        )
        names = [c[0] for c in cur.description]
        return [
            row
            for values in cur
            if (row := dict(zip(names, values, strict=True)))
            and (kind is None or row["reason"] == kind or row["rule"] == kind)
            and (actor is None or row["sponsor_actor_id"] == actor)
            and (node is None or row["node_id"] == node)
        ]

    def sponsors(self, kind, node=None):
        return sorted(r["sponsor_actor_id"] for r in self.ledger(kind, node=node))

    def flush(self, seconds=0):
        if seconds:
            self.clock.advance(seconds)
        self.store.settle_pending_reputation(now=self.clock.now())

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
            if status == 429:
                assert data["error"]["code"] == "RATE_LIMITED"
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

    def propose(self, actor="author", parent=None, direction="lab", **extra):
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
            "payload": {"claim": uuid4().hex},
            **extra,
        }
        return self.request(
            "POST", f"/directions/{direction}/nodes", actor, body, status=201
        )["node_id"]

    def node(self, nid):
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

    def audit(self, actor="auditor", verdict="PASS"):
        return self.submit(
            actor,
            self.claim(actor, AUDIT),
            verdict=verdict,
            rubric_receipt={},
            reason_code="RUBRIC",
        )

    def evidence(self, actor="runner", score=1, **extra):
        return self.submit(
            actor,
            self.claim(actor, RUN),
            evidence_payload={"primary_score": score},
            **extra,
        )

    def vote(self, actor="first", verdict="PASS", **kwargs):
        if verdict == "FAIL" and "rejection_scope" not in kwargs:
            kwargs["rejection_scope"] = "EMPIRICAL_FAILURE"
        return self.submit(
            actor,
            self.claim(actor, VOTE),
            verdict=verdict,
            review_receipt={},
            reason_code="TEST",
            **kwargs,
        )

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
