"""HTTP black-box conformance tests for v0.2 Tier 1 structural re-pins.

Covers `POST`/`GET /api/v1/nodes/{node_id}/repins`, dedup & concurrent duplicate
`409`, `DENIED` on `FAIL`, derived `EXPIRED`, descendant self-healing, mirror
invariant A2 (`UPHOLD_KILL` -> `409 INVALID_TRANSITION`), rollback slashing and
cooldown, mid-review invalidation races (`409 STAGE_INVALIDATED` + `SUPERSEDED`),
and cross-sponsor separation on `REPIN_REVIEW`.

ZERO `src/avgrs` imports, ZERO SQLite or filesystem access.
"""

from __future__ import annotations

import threading

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    assert_error,
    claim_lease_ok,
    idempotency_key,
)
from ._v02 import (
    ARBITER_ROLES,
    claim_optional,
    claim_until_hit,
    create_direction,
    create_node,
    get_rep,
    invite_user,
    isolated_rep_cohort,
    register_user,
    replace_parent_acceptance,
    require_v02_swarm,
    seed_rep,
    submit_audit,
    submit_evidence,
    submit_review,
)


def _advance_isolated(
    base_url: str,
    dir_id: str,
    *,
    proposer: ApiClient,
    aud_id: str,
    auditor: ApiClient,
    evidencer: ApiClient,
    rev_id: str,
    reviewer: ApiClient,
    claim: str,
    lineage_kind: str = "NOVEL",
    parents=(),
) -> tuple[str, str]:
    node = create_node(
        proposer, dir_id, claim, lineage_kind=lineage_kind, parents=parents
    )
    node_id = str(node["node_id"])
    seed_rep(base_url, aud_id, 10.0)
    la = claim_lease_ok(auditor, "SEMANTIC_AUDIT", direction_ids=[dir_id])
    submit_audit(auditor, la, "PASS")
    seed_rep(base_url, aud_id, 0.0)
    le = claim_lease_ok(evidencer, "EVIDENCE_RUN", direction_ids=[dir_id])
    submit_evidence(evidencer, le, 1.0)
    seed_rep(base_url, rev_id, 18.0)
    lr = claim_lease_ok(reviewer, "ACCEPTANCE_REVIEW", direction_ids=[dir_id])
    tx_id = str(submit_review(reviewer, lr, "PASS")["tx_ids"][0])
    seed_rep(base_url, rev_id, 0.0)
    return node_id, tx_id


def _setup_replaced_parent_graph(base_url: str, admin: ApiClient, cohort: list[str]):
    """Build A (replaced a_old -> a_new), child B pinning a_old, and grandchild C."""
    direction = create_direction(
        admin,
        strict_role_separation=True,
        appeal_cooldown_sec=30.0,
        dispute_ttl=120.0,
    )
    dir_id = str(direction["direction_id"])

    def _reg(prefix: str) -> tuple[str, ApiClient]:
        aid, _, cli = register_user(base_url, prefix)
        cohort.append(aid)
        seed_rep(base_url, aid, 0.0)
        return aid, cli

    def _inv(prefix: str, roles=ARBITER_ROLES) -> tuple[str, ApiClient]:
        aid, _, cli = invite_user(base_url, admin, prefix, roles=roles)
        cohort.append(aid)
        seed_rep(base_url, aid, 0.0)
        return aid, cli

    # Give creator/a_new/requester ARBITER_ROLES so separation is tested at Gate 4
    # (not Gate 0 role check); keep them at rep=0.0 unless explicitly probing.
    _, prop_a = _inv("rp-pa")
    prop_a_id = cohort[-1]
    aud_a_id, aud_a = _reg("rp-aa")
    _, ev_a = _reg("rp-ea")
    rev_a_id, rev_a = _inv("rp-ra")

    _, prop_b = _inv("rp-pb")
    prop_b_id = cohort[-1]
    aud_b_id, aud_b = _reg("rp-ab")
    _, ev_b = _reg("rp-eb")
    rev_b_id, rev_b = _reg("rp-rb")
    _, prop_c = _reg("rp-pc")

    _, req_cli = _inv("rp-req")
    req_id = cohort[-1]
    arb_id, arb_cli = _inv("rp-arb")
    disp_arb_id, disp_arb = _inv("rp-darb")

    # Isolate each stage's designated worker so exclusive draws stay deterministic.
    a_id, a_old = _advance_isolated(
        base_url,
        dir_id,
        proposer=prop_a,
        aud_id=aud_a_id,
        auditor=aud_a,
        evidencer=ev_a,
        rev_id=rev_a_id,
        reviewer=rev_a,
        claim="a",
    )
    b_id, b_tx = _advance_isolated(
        base_url,
        dir_id,
        proposer=prop_b,
        aud_id=aud_b_id,
        auditor=aud_b,
        evidencer=ev_b,
        rev_id=rev_b_id,
        reviewer=rev_b,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a_id, "parent_tx_id": a_old}],
        claim="b",
    )
    c_id, _ = _advance_isolated(
        base_url,
        dir_id,
        proposer=prop_c,
        aud_id=aud_b_id,
        auditor=aud_b,
        evidencer=ev_b,
        rev_id=rev_b_id,
        reviewer=rev_b,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": b_id, "parent_tx_id": b_tx}],
        claim="c",
    )

    seed_rep(base_url, disp_arb_id, 25.0)
    a_new = replace_parent_acceptance(
        base_url,
        dir_id,
        a_id,
        a_old,
        opener=req_cli,
        arbiter=disp_arb,
        reviewer=rev_a,
        cooldown_sec=30.0,
        arb_id=disp_arb_id,
        rev_id=rev_a_id,
    )
    # Keep only arb_cli at repin_min_rep (50 >= 40) while disp_arb stays at 25.
    seed_rep(base_url, rev_a_id, 0.0)
    seed_rep(base_url, arb_id, 50.0)
    return {
        "dir_id": dir_id,
        "a_id": a_id,
        "a_old": a_old,
        "a_new": a_new,
        "b_id": b_id,
        "b_tx": b_tx,
        "c_id": c_id,
        "prop_a": prop_a,
        "prop_a_id": prop_a_id,
        "rev_a": rev_a,
        "rev_a_id": rev_a_id,
        "prop_b": prop_b,
        "prop_b_id": prop_b_id,
        "requester": req_cli,
        "req_id": req_id,
        "arb_id": arb_id,
        "arbiter": arb_cli,
        "disp_arb_id": disp_arb_id,
        "disp_arb": disp_arb,
    }


def _repin_body(g: dict[str, object], rationale: str = "Check diff.") -> dict[str, str]:
    return {
        "parent_node_id": str(g["a_id"]),
        "old_parent_tx_id": str(g["a_old"]),
        "new_parent_tx_id": str(g["a_new"]),
        "rationale": rationale,
    }


def _repin_submit(
    client: ApiClient,
    lease: dict[str, object],
    g: dict[str, object],
    verdict: str,
    *,
    new_parent_tx_id: str | None = None,
    reason_code: str | None = None,
):
    body: dict[str, object] = {
        "claim_token": lease["claim_token"],
        "verdict": verdict,
        "target_parent_node_id": str(g["a_id"]),
        "old_parent_tx_id": str(g["a_old"]),
        "new_parent_tx_id": new_parent_tx_id or str(g["a_new"]),
        "diff_receipt": {"metrics_compatible": verdict == "PASS"},
    }
    if reason_code is not None:
        body["reason_code"] = reason_code
    return client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=body,
        idem_key=idempotency_key("repin-sub"),
    )


def test_repin_http_lifecycle_dedup_concurrent_race_denied_and_expiry() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        g = _setup_replaced_parent_graph(base_url, admin, cohort)
        req_cli: ApiClient = g["requester"]
        arb: ApiClient = g["arbiter"]
        b_id = str(g["b_id"])
        dir_id = str(g["dir_id"])

        # Concurrent duplicate OPEN requests: exactly 1 succeeds (201), 1 returns 409.
        barrier = threading.Barrier(2)
        statuses: list[int] = []
        created_ids: list[str] = []
        lock = threading.Lock()

        def _race(idx: int) -> None:
            barrier.wait()
            resp = req_cli.post(
                f"{API_PREFIX}/nodes/{b_id}/repins",
                json_body=_repin_body(g, f"Race {idx}"),
            )
            with lock:
                statuses.append(resp.status)
                if resp.status == 201:
                    created_ids.append(str(resp.json_dict()["repin_id"]))

        t1 = threading.Thread(target=_race, args=(1,))
        t2 = threading.Thread(target=_race, args=(2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert sorted(statuses) == [201, 409], statuses
        assert len(created_ids) == 1

        lst = req_cli.get(f"{API_PREFIX}/nodes/{b_id}/repins")
        assert lst.status == 200, lst.text()
        items = lst.json_dict()["items"]
        assert [str(i["repin_id"]) for i in items] == created_ids
        assert items[0]["status"] == "OPEN"

        # FAIL verdict records DENIED and keeps B tainted.
        lr = claim_lease_ok(arb, "REPIN_REVIEW", direction_ids=[dir_id])
        fail_resp = _repin_submit(arb, lr, g, "FAIL", reason_code="MATERIAL_DIFF")
        assert fail_resp.status == 200, fail_resp.text()
        after = req_cli.get(f"{API_PREFIX}/nodes/{b_id}/repins").json_dict()["items"]
        assert after[0]["status"] == "DENIED"
        assert req_cli.get(f"{API_PREFIX}/nodes/{b_id}").json_dict()["tainted"] is True

        # Re-open and advance past dispute_ttl -> derived EXPIRED status.
        r2 = req_cli.post(f"{API_PREFIX}/nodes/{b_id}/repins", json_body=_repin_body(g))
        assert r2.status == 201, r2.text()
        advance_clock(ApiClient(base_url, token=None), 130.0)
        exp_items = req_cli.get(f"{API_PREFIX}/nodes/{b_id}/repins").json_dict()[
            "items"
        ]
        assert any(i["status"] == "EXPIRED" for i in exp_items)


def test_repin_approval_heals_descendants_mirror_a2_rollback_slash_and_separation():
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        g = _setup_replaced_parent_graph(base_url, admin, cohort)
        req_cli: ApiClient = g["requester"]
        arb: ApiClient = g["arbiter"]
        disp_arb: ApiClient = g["disp_arb"]
        b_id = str(g["b_id"])
        c_id = str(g["c_id"])
        dir_id = str(g["dir_id"])

        assert req_cli.get(f"{API_PREFIX}/nodes/{b_id}").json_dict()["tainted"] is True
        assert req_cli.get(f"{API_PREFIX}/nodes/{c_id}").json_dict()["tainted"] is True

        r_open = req_cli.post(
            f"{API_PREFIX}/nodes/{b_id}/repins", json_body=_repin_body(g)
        )
        assert r_open.status == 201, r_open.text()

        # Blocked sponsors cannot claim REPIN_REVIEW (creator, a_new actors, requester),
        # even when holding ARBITER_ROLES and rep >= repin_min_rep.
        seed_rep(base_url, str(g["arb_id"]), 0.0)
        for blocked_id, blocked_cli in (
            (str(g["prop_b_id"]), g["prop_b"]),
            (str(g["prop_a_id"]), g["prop_a"]),
            (str(g["rev_a_id"]), g["rev_a"]),
            (str(g["req_id"]), req_cli),
        ):
            seed_rep(base_url, blocked_id, 50.0)
            assert claim_optional(blocked_cli, "REPIN_REVIEW", dir_id) is None
            seed_rep(base_url, blocked_id, 0.0)
        seed_rep(base_url, str(g["arb_id"]), 50.0)

        # Approve via dedicated REPIN_REVIEW lease.
        rep_before = get_rep(arb)
        assert rep_before is not None
        lr = claim_lease_ok(arb, "REPIN_REVIEW", direction_ids=[dir_id])
        ok = _repin_submit(arb, lr, g, "PASS")
        assert ok.status == 200, ok.text()
        repin_tx = str(ok.json_dict()["tx_ids"][0])

        b_view = req_cli.get(f"{API_PREFIX}/nodes/{b_id}").json_dict()
        c_view = req_cli.get(f"{API_PREFIX}/nodes/{c_id}").json_dict()
        assert b_view["tainted"] is False
        assert c_view["tainted"] is False
        assert b_view["parents"] == [
            {"parent_node_id": g["a_id"], "parent_tx_id": g["a_old"]}
        ]
        assert b_view["effective_parents"] == [
            {"parent_node_id": g["a_id"], "parent_tx_id": g["a_new"]}
        ]
        listed = req_cli.get(f"{API_PREFIX}/nodes/{b_id}/repins").json_dict()["items"]
        assert listed[0]["status"] == "APPROVED"

        # Mirror invariant A2: UPHOLD_KILL targeting repin_tx -> 409 INVALID_TRANSITION.
        d_resp = req_cli.post(
            f"{API_PREFIX}/nodes/{b_id}/disputes",
            json_body={
                "target_tx_id": repin_tx,
                "reason_code": "BAD_REPIN",
                "rationale": "a_new invalidated B.",
            },
        )
        assert d_resp.status == 201, d_resp.text()
        d_cli, ld = claim_until_hit([disp_arb, arb], "DISPUTE_REVIEW", dir_id)[0]
        bad_kill = d_cli.post(
            f"{API_PREFIX}/leases/{ld['lease_id']}/submit",
            json_body={
                "claim_token": ld["claim_token"],
                "verdict": "UPHOLD_KILL",
                "reason_code": "BAD_REPIN",
                "adjudication_receipt": {"ok": True},
            },
            idem_key=idempotency_key("bad-kill"),
        )
        assert_error(bad_kill, 409, "INVALID_TRANSITION")

        # Reusing the unconsumed lease for UPHOLD_ROLLBACK succeeds, re-taints B & C,
        # sets cooldown, and proportionally slashes repin arbiter.
        undo = d_cli.post(
            f"{API_PREFIX}/leases/{ld['lease_id']}/submit",
            json_body={
                "claim_token": ld["claim_token"],
                "verdict": "UPHOLD_ROLLBACK",
                "reason_code": "BAD_REPIN",
                "adjudication_receipt": {"ok": True},
            },
            idem_key=idempotency_key("repin-undo"),
        )
        assert undo.status == 200, undo.text()
        b_after = req_cli.get(f"{API_PREFIX}/nodes/{b_id}").json_dict()
        assert b_after["tainted"] is True
        assert req_cli.get(f"{API_PREFIX}/nodes/{c_id}").json_dict()["tainted"] is True
        assert b_after["cooldown_until"] is not None
        rep_after = get_rep(arb)
        assert rep_after is not None and rep_after < rep_before


def test_repin_invalidation_races_target_or_child_shifted() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        g = _setup_replaced_parent_graph(base_url, admin, cohort)
        req_cli: ApiClient = g["requester"]
        arb: ApiClient = g["arbiter"]
        disp_arb: ApiClient = g["disp_arb"]
        rev_a: ApiClient = g["rev_a"]
        dir_id = str(g["dir_id"])
        a_id = str(g["a_id"])
        b_id = str(g["b_id"])

        # Race 1: a_new rolled back mid-review -> 409 STAGE_INVALIDATED + SUPERSEDED.
        r1 = req_cli.post(f"{API_PREFIX}/nodes/{b_id}/repins", json_body=_repin_body(g))
        assert r1.status == 201, r1.text()
        req1_id = str(r1.json_dict()["repin_id"])
        lr1 = claim_lease_ok(arb, "REPIN_REVIEW", direction_ids=[dir_id])

        req_cli.post(
            f"{API_PREFIX}/nodes/{a_id}/disputes",
            json_body={
                "target_tx_id": g["a_new"],
                "reason_code": "SHIFT_A",
                "rationale": "Shift target mid-review.",
            },
        )
        d1_cli, ld1 = claim_until_hit([disp_arb, arb], "DISPUTE_REVIEW", dir_id)[0]
        u1 = d1_cli.post(
            f"{API_PREFIX}/leases/{ld1['lease_id']}/submit",
            json_body={
                "claim_token": ld1["claim_token"],
                "verdict": "UPHOLD_ROLLBACK",
                "reason_code": "SHIFT_A",
                "adjudication_receipt": {"ok": True},
            },
            idem_key=idempotency_key("shift-a"),
        )
        assert u1.status == 200, u1.text()
        assert_error(_repin_submit(arb, lr1, g, "PASS"), 409, "STAGE_INVALIDATED")
        items1 = req_cli.get(f"{API_PREFIX}/nodes/{b_id}/repins").json_dict()["items"]
        assert next(i for i in items1 if i["repin_id"] == req1_id)["status"] == (
            "SUPERSEDED"
        )

        # Race 2: re-accept A, open new repin, roll back B mid-review.
        advance_clock(ApiClient(base_url, token=None), 31.0)
        seed_rep(base_url, str(g["disp_arb_id"]), 0.0)
        seed_rep(base_url, str(g["arb_id"]), 0.0)
        seed_rep(base_url, str(g["rev_a_id"]), 18.0)
        lra = claim_lease_ok(rev_a, "ACCEPTANCE_REVIEW", direction_ids=[dir_id])
        reacc = rev_a.post(
            f"{API_PREFIX}/leases/{lra['lease_id']}/submit",
            json_body={
                "claim_token": lra["claim_token"],
                "payload": {"verdict": "PASS", "review_receipt": {"ok": True}},
            },
            idem_key=idempotency_key("reacc-a"),
        )
        assert reacc.status == 200, reacc.text()
        a_new2 = str(reacc.json_dict()["tx_ids"][0])
        seed_rep(base_url, str(g["rev_a_id"]), 0.0)
        seed_rep(base_url, str(g["disp_arb_id"]), 25.0)
        seed_rep(base_url, str(g["arb_id"]), 50.0)

        r2 = req_cli.post(
            f"{API_PREFIX}/nodes/{b_id}/repins",
            json_body={**_repin_body(g), "new_parent_tx_id": a_new2},
        )
        assert r2.status == 201, r2.text()
        req2_id = str(r2.json_dict()["repin_id"])
        lr2 = claim_lease_ok(arb, "REPIN_REVIEW", direction_ids=[dir_id])

        req_cli.post(
            f"{API_PREFIX}/nodes/{b_id}/disputes",
            json_body={
                "target_tx_id": g["b_tx"],
                "reason_code": "SHIFT_B",
                "rationale": "Shift child B mid-review.",
            },
        )
        d2_cli, ld2 = claim_until_hit([disp_arb, arb], "DISPUTE_REVIEW", dir_id)[0]
        u2 = d2_cli.post(
            f"{API_PREFIX}/leases/{ld2['lease_id']}/submit",
            json_body={
                "claim_token": ld2["claim_token"],
                "verdict": "UPHOLD_ROLLBACK",
                "reason_code": "SHIFT_B",
                "adjudication_receipt": {"ok": True},
            },
            idem_key=idempotency_key("shift-b"),
        )
        assert u2.status == 200, u2.text()
        assert_error(
            _repin_submit(arb, lr2, g, "PASS", new_parent_tx_id=a_new2),
            409,
            "STAGE_INVALIDATED",
        )
        items2 = req_cli.get(f"{API_PREFIX}/nodes/{b_id}/repins").json_dict()["items"]
        assert next(i for i in items2 if i["repin_id"] == req2_id)["status"] == (
            "SUPERSEDED"
        )
