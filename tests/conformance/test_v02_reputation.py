"""HTTP black-box conformance tests for v0.2 Tier 2 reputation semantics.

Uses `GET /api/v1/me/reputation` and `--test-clock`-gated
`POST /api/v1/_test/reputation` / `POST /api/v1/_test/canaries` without exposing
or inspecting internal DB tables (`rep_ledger`, `work_assignments`,
`actor_reputation`).

Covers:
- Snapshot cutoffs (`node.created_at`, `dispute.opened_at`, `repin.created_at`)
- Separate `repin_min_rep` & role-tier gates
- Canary onboarding ladder from `rep = 0` + blinded canary shape / `404`
- Delayed settlement, pair diminishing returns, epoch reset, dispute hold, and
  `DISMISS` release
- Pending-credit Undo/Redo observable behavior
- Lazy flush on `claim_lease` and on unrelated slash
- S1/S3 slashing, `RESTORE` floor clamping, and double-slash net balance guard
- Good-faith vs. frivolous `DISMISS`

ZERO `src/avgrs` imports, ZERO SQLite or filesystem access.
"""

from __future__ import annotations

import pytest

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    claim_lease_ok,
    get_clock,
    idempotency_key,
)
from ._v02 import (
    ARBITER_ROLES,
    assert_not_found_on_node_and_events,
    claim_optional,
    claim_until_hit,
    create_direction,
    create_node,
    get_rep,
    invite_user,
    isolated_rep_cohort,
    register_canary,
    register_user,
    replace_parent_acceptance,
    require_v02_canary,
    require_v02_swarm,
    reserve_reviewers,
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


def _submit_dispute(
    client: ApiClient,
    lease: dict[str, object],
    verdict: str,
    reason_code: str,
    *,
    dismissal_kind: str | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "claim_token": lease["claim_token"],
        "verdict": verdict,
        "reason_code": reason_code,
        "adjudication_receipt": {"checked": True},
    }
    if dismissal_kind is not None:
        body["dismissal_kind"] = dismissal_kind
    resp = client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=body,
        idem_key=idempotency_key("rep-disp"),
    )
    assert resp.status == 200, resp.text()
    return resp.json_dict()


def test_snapshot_cutoffs_node_dispute_and_repin() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin, appeal_cooldown_sec=30.0)
        dir_id = str(direction["direction_id"])

        a1_id, _, a1 = register_user(base_url, "sc-1")
        a2_id, _, a2 = register_user(base_url, "sc-2")
        cohort.extend([a1_id, a2_id])
        seed_rep(base_url, a1_id, 0.0)
        seed_rep(base_url, a2_id, 0.0)

        runner_id, _, runner = register_user(base_url, "runner")
        cohort.append(runner_id)
        seed_rep(base_url, runner_id, 0)
        # node.created_at cutoff: a3 joins AFTER node creation.
        node = create_node(a1, dir_id, "snap-node")
        advance_clock(anon, 10.0)
        a3_id, _, a3 = invite_user(base_url, admin, "sc-3", roles=ARBITER_ROLES)
        cohort.append(a3_id)
        seed_rep(base_url, a3_id, 25.0)

        assert claim_optional(a3, "SEMANTIC_AUDIT", dir_id) is None
        seed_rep(base_url, a2_id, 10.0)
        la = claim_lease_ok(a2, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        aud_tx = str(submit_audit(a2, la, "PASS")["tx_ids"][0])

        # EVIDENCE_RUN stays open; ACCEPTANCE_REVIEW still uses node.created_at.
        le = claim_lease_ok(runner, "EVIDENCE_RUN", direction_ids=[dir_id])
        submit_evidence(runner, le, 1.0)
        assert claim_optional(a3, "ACCEPTANCE_REVIEW", dir_id) is None

        # dispute.opened_at cutoff: a3 CAN draw, a4 (joined later) gets 204.
        seed_rep(base_url, a3_id, 0)
        advance_clock(anon, 5.0)
        d_resp = a1.post(
            f"{API_PREFIX}/nodes/{node['node_id']}/disputes",
            json_body={
                "target_tx_id": aud_tx,
                "reason_code": "CUTOFF_DISP",
                "rationale": "Test dispute cutoff.",
            },
        )
        assert d_resp.status == 201, d_resp.text()
        advance_clock(anon, 5.0)
        a4_id, _, a4 = invite_user(base_url, admin, "sc-4", roles=ARBITER_ROLES)
        cohort.append(a4_id)
        seed_rep(base_url, a4_id, 25.0)
        assert claim_optional(a4, "DISPUTE_REVIEW", dir_id) is None
        seed_rep(base_url, a3_id, 25.0)
        assert claim_optional(a3, "DISPUTE_REVIEW", dir_id) is not None


def test_repin_snapshot_cutoff_uses_repin_created_at() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin, appeal_cooldown_sec=30.0)
        dir_id = str(direction["direction_id"])
        replacements = reserve_reviewers(base_url, admin, cohort)

        ids = {}
        clis = {}
        for name in ("rp-p", "rp-a", "rp-e", "rp-r"):
            aid, _, cli = register_user(base_url, name)
            cohort.append(aid)
            seed_rep(base_url, aid, 0.0)
            ids[name], clis[name] = aid, cli
        disp_id, _, disp_cli = invite_user(base_url, admin, "rp-d", roles=ARBITER_ROLES)
        cohort.append(disp_id)
        seed_rep(base_url, disp_id, 0.0)

        a_id, a_old = _advance_isolated(
            base_url,
            dir_id,
            proposer=clis["rp-p"],
            aud_id=ids["rp-a"],
            auditor=clis["rp-a"],
            evidencer=clis["rp-e"],
            rev_id=ids["rp-r"],
            reviewer=clis["rp-r"],
            claim="rc-a",
        )
        b_id, _ = _advance_isolated(
            base_url,
            dir_id,
            proposer=clis["rp-p"],
            aud_id=ids["rp-a"],
            auditor=clis["rp-a"],
            evidencer=clis["rp-e"],
            rev_id=ids["rp-r"],
            reviewer=clis["rp-r"],
            lineage_kind="EXPLOIT",
            parents=[{"parent_node_id": a_id, "parent_tx_id": a_old}],
            claim="rc-b",
        )
        seed_rep(base_url, disp_id, 25.0)
        a_new = replace_parent_acceptance(
            base_url,
            dir_id,
            a_id,
            a_old,
            opener=clis["rp-p"],
            arbiter=disp_cli,
            reviewers=replacements,
            cooldown_sec=30.0,
            arb_id=disp_id,
        )
        seed_rep(base_url, ids["rp-r"], 0.0)
        seed_rep(base_url, disp_id, 0.0)

        # a5 joins after B.created_at, BEFORE repin.created_at -> eligible.
        advance_clock(anon, 10.0)
        a5_id, _, a5 = invite_user(base_url, admin, "rp-5", roles=ARBITER_ROLES)
        cohort.append(a5_id)
        seed_rep(base_url, a5_id, 0)
        advance_clock(anon, 5.0)
        r_resp = clis["rp-p"].post(
            f"{API_PREFIX}/nodes/{b_id}/repins",
            json_body={
                "parent_node_id": a_id,
                "old_parent_tx_id": a_old,
                "new_parent_tx_id": a_new,
                "rationale": "Test repin cutoff.",
            },
        )
        assert r_resp.status == 201, r_resp.text()
        # a6 joins AFTER repin.created_at -> blocked with 204.
        advance_clock(anon, 5.0)
        a6_id, _, a6 = invite_user(base_url, admin, "rp-6", roles=ARBITER_ROLES)
        cohort.append(a6_id)
        seed_rep(base_url, a6_id, 50.0)
        assert claim_optional(a6, "REPIN_REVIEW", dir_id) is None
        seed_rep(base_url, a5_id, 50)
        assert claim_optional(a5, "REPIN_REVIEW", dir_id) is not None


def test_role_tier_gates_and_separate_repin_min_rep_knob() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin, appeal_cooldown_sec=30.0)
        dir_id = str(direction["direction_id"])
        replacements = reserve_reviewers(base_url, admin, cohort)

        prop_id, _, prop = register_user(base_url, "tier-p")
        low_id, _, low = register_user(base_url, "tier-low")
        mid_id, _, mid = register_user(base_url, "tier-mid")
        rev_id, _, rev = register_user(base_url, "tier-rev")
        arb_id, _, arb = invite_user(base_url, admin, "tier-arb", roles=ARBITER_ROLES)
        cohort.extend([prop_id, low_id, mid_id, rev_id, arb_id])
        seed_rep(base_url, prop_id, 0.0)
        seed_rep(base_url, low_id, 2.0)  # < audit_min_rep (5)
        seed_rep(base_url, mid_id, 10.0)  # >= 5, < review_min_rep (15)
        seed_rep(base_url, rev_id, 0.0)
        seed_rep(base_url, arb_id, 0.0)

        a_id = str(create_node(prop, dir_id, "tier-a")["node_id"])
        assert claim_optional(low, "SEMANTIC_AUDIT", dir_id) is None
        la = claim_lease_ok(mid, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(mid, la, "PASS")
        le = claim_lease_ok(low, "EVIDENCE_RUN", direction_ids=[dir_id])
        submit_evidence(low, le, 1.0)
        # Use a fresh sponsor. Strict separation already excludes the auditor.
        seed_rep(base_url, rev_id, 10.0)
        assert claim_optional(rev, "ACCEPTANCE_REVIEW", dir_id) is None
        seed_rep(base_url, mid_id, 0.0)
        seed_rep(base_url, rev_id, 18.0)
        lr = claim_lease_ok(rev, "ACCEPTANCE_REVIEW", direction_ids=[dir_id])
        a_old = str(submit_review(rev, lr, "PASS")["tx_ids"][0])

        # Build child B pinning a_old and replace A -> a_new.
        seed_rep(base_url, rev_id, 0.0)
        b_id, _ = _advance_isolated(
            base_url,
            dir_id,
            proposer=prop,
            aud_id=mid_id,
            auditor=mid,
            evidencer=low,
            rev_id=rev_id,
            reviewer=rev,
            lineage_kind="EXPLOIT",
            parents=[{"parent_node_id": a_id, "parent_tx_id": a_old}],
            claim="tier-b",
        )
        seed_rep(base_url, arb_id, 30.0)  # >= dispute_min_rep (20), < repin (40)
        a_new = replace_parent_acceptance(
            base_url,
            dir_id,
            a_id,
            a_old,
            opener=prop,
            arbiter=arb,
            reviewers=replacements,
            cooldown_sec=30.0,
            arb_id=arb_id,
        )
        seed_rep(base_url, arb_id, 30.0)
        seed_rep(base_url, rev_id, 0.0)
        r_resp = prop.post(
            f"{API_PREFIX}/nodes/{b_id}/repins",
            json_body={
                "parent_node_id": a_id,
                "old_parent_tx_id": a_old,
                "new_parent_tx_id": a_new,
                "rationale": "Test repin_min_rep knob.",
            },
        )
        assert r_resp.status == 201, r_resp.text()
        # rep=30 can run DISPUTE_REVIEW (>=20), NOT REPIN_REVIEW (<40).
        assert claim_optional(arb, "REPIN_REVIEW", dir_id) is None
        seed_rep(base_url, arb_id, 45.0)
        assert claim_optional(arb, "REPIN_REVIEW", dir_id) is not None


def test_canary_onboarding_ladder_and_blinded_shape_from_zero_rep() -> None:
    base_url, admin = require_v02_canary()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin, blind_review_leases=True)
        dir_id = str(direction["direction_id"])
        admin_id = str(admin.get(f"{API_PREFIX}/me").json_dict()["actor_id"])

        prop_id, _, prop = register_user(base_url, "can-p")
        new_id, _, new_cli = register_user(base_url, "can-new")
        cohort.extend([prop_id, new_id])
        assert get_rep(new_cli) == pytest.approx(0.0)

        # Register and claim a real node as control to capture blinded keys.
        create_node(new_cli, dir_id, "real-claim")
        seed_rep(base_url, prop_id, 10.0)
        real_lease = claim_lease_ok(prop, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(prop, real_lease, "FAIL")
        seed_rep(base_url, prop_id, 0.0)

        # Passing canary claimed by a rep=0 sponsor -> matches blinded keys & 404s.
        pass_canary_id = register_canary(
            base_url, dir_id, {"claim": "canary-pass"}, "PASS"
        )
        pool = [(new_id, new_cli), (prop_id, prop), (admin_id, admin)]
        c1_hits = claim_until_hit(
            [c for _, c in pool], "SEMANTIC_AUDIT", dir_id, worker_prefix="can1"
        )
        assert len(c1_hits) == 1
        c1_cli, c1 = c1_hits[0]
        assert get_rep(c1_cli) == pytest.approx(0.0)
        assert set(c1.keys()) == set(real_lease.keys())
        c1_masked = str(c1["node_id"])
        assert c1_masked != pass_canary_id
        assert_not_found_on_node_and_events(c1_cli, c1_masked)
        submit_audit(c1_cli, c1, "PASS")
        rep_after_pass = get_rep(c1_cli)
        assert rep_after_pass is not None and rep_after_pass > 0.0

        # S3: Failing a blinded canary slashes strictly below prior rep.
        # Equalize pool rep so whichever actor draws the canary demonstrates the slash.
        for aid, _ in pool:
            seed_rep(base_url, aid, 16.0)
        register_canary(base_url, dir_id, {"claim": "canary-fail"}, "FAIL")
        c2_hits = claim_until_hit(
            [c for _, c in pool], "SEMANTIC_AUDIT", dir_id, worker_prefix="can2"
        )
        assert len(c2_hits) == 1
        c2_cli, c2 = c2_hits[0]
        submit_audit(c2_cli, c2, "PASS")
        rep_after_fail = get_rep(c2_cli)
        assert rep_after_fail is not None and rep_after_fail < 15.0


def test_delayed_settlement_pair_decay_epoch_reset_dispute_hold_and_release() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(
            admin, credit_settlement_mode="TIMER_WITH_CLAWBACK"
        )
        dir_id = str(direction["direction_id"])

        prop_id, _, prop = register_user(base_url, "ds-p")
        aud_id, _, aud = register_user(base_url, "ds-a")
        disp_id, _, disp = register_user(base_url, "ds-d")
        arb_id, _, arb = invite_user(base_url, admin, "ds-arb", roles=ARBITER_ROLES)
        cohort.extend([prop_id, aud_id, disp_id, arb_id])
        seed_rep(base_url, prop_id, 0.0)
        seed_rep(base_url, disp_id, 0.0)
        seed_rep(base_url, arb_id, 0.0)
        seed_rep(base_url, aud_id, 10.0)

        # Earn both credits in one 300s epoch, even with a shared test clock.
        advance_clock(anon, 300 - float(get_clock(anon)["now"]) % 300)
        # First audit does not credit rep immediately.
        create_node(prop, dir_id, "ds-1")
        l1 = claim_lease_ok(aud, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(aud, l1, "PASS")
        assert get_rep(aud) == pytest.approx(10.0)

        # Advance past settle_window_sec (60s) and flush via claim.
        advance_clock(anon, 61.0)
        create_node(prop, dir_id, "ds-2")
        l2 = claim_lease_ok(aud, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        rep_after_1 = get_rep(aud)
        assert rep_after_1 is not None
        gain_1 = rep_after_1 - 10.0
        assert gain_1 == pytest.approx(4.0)  # base_rep_gain

        # Repeat audit with same creator settles with smaller gain (1 / (1 + c_pair)).
        tx2 = str(submit_audit(aud, l2, "PASS")["tx_ids"][0])
        # Open dispute holds settlement even past settle_window_sec.
        disp.post(
            f"{API_PREFIX}/nodes/{l2['node_id']}/disputes",
            json_body={
                "target_tx_id": tx2,
                "reason_code": "HOLD",
                "rationale": "Hold settlement.",
            },
        )
        advance_clock(anon, 61.0)
        claim_optional(aud, "SEMANTIC_AUDIT", dir_id)
        assert get_rep(aud) == pytest.approx(rep_after_1)

        # DISMISS releases the hold; next claim flushes the smaller pair-decayed gain.
        seed_rep(base_url, arb_id, 25.0)
        ld = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(arb, ld, "DISMISS", "OK", dismissal_kind="GOOD_FAITH")
        seed_rep(base_url, arb_id, 0.0)
        claim_optional(aud, "SEMANTIC_AUDIT", dir_id)
        rep_after_2 = get_rep(aud)
        assert rep_after_2 is not None
        gain_2 = rep_after_2 - rep_after_1
        assert gain_2 == pytest.approx(1.0)  # 5.0 epoch cap minus 4.0 reserved

        # Advancing past epoch_duration_sec (300s) resets epoch gain cap.
        advance_clock(anon, 301.0)
        create_node(prop, dir_id, "ds-3")
        l3 = claim_lease_ok(aud, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(aud, l3, "PASS")
        advance_clock(anon, 61.0)
        claim_optional(aud, "SEMANTIC_AUDIT", dir_id)
        rep_after_3 = get_rep(aud)
        assert rep_after_3 is not None and rep_after_3 > rep_after_2


def test_pending_credit_undo_redo_and_lazy_flush_on_unrelated_slash() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(
            admin,
            appeal_cooldown_sec=30.0,
            credit_settlement_mode="TIMER_WITH_CLAWBACK",
        )
        dir_id = str(direction["direction_id"])

        prop_id, _, prop = register_user(base_url, "ur-p")
        a1_id, _, a1 = register_user(base_url, "ur-a1")
        a2_id, _, a2 = register_user(base_url, "ur-a2")
        disp_id, _, disp = register_user(base_url, "ur-d")
        arb_id, _, arb = invite_user(base_url, admin, "ur-arb", roles=ARBITER_ROLES)
        cohort.extend([prop_id, a1_id, a2_id, disp_id, arb_id])
        seed_rep(base_url, prop_id, 0.0)
        seed_rep(base_url, disp_id, 0.0)
        seed_rep(base_url, a1_id, 20.0)
        seed_rep(base_url, a2_id, 0.0)
        seed_rep(base_url, arb_id, 0.0)

        appeal_id, _, appeal = invite_user(
            base_url, admin, "appeal", roles=ARBITER_ROLES
        )
        cohort.append(appeal_id)
        seed_rep(base_url, appeal_id, 0)
        # (a) Unsettled credit overturned before maturity -> stays unsettled past
        # original settle_window_sec, then Redo lets next flush settle immediately.
        n1 = str(create_node(prop, dir_id, "ur-1")["node_id"])
        l1 = claim_lease_ok(a1, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        aud1_tx = str(submit_audit(a1, l1, "PASS")["tx_ids"][0])
        seed_rep(base_url, arb_id, 25.0)
        disp.post(
            f"{API_PREFIX}/nodes/{n1}/disputes",
            json_body={
                "target_tx_id": aud1_tx,
                "reason_code": "UNDO1",
                "rationale": "Undo before maturity.",
            },
        )
        ld1 = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        undo1_tx = str(
            _submit_dispute(arb, ld1, "UPHOLD_ROLLBACK", "UNDO1")["tx_ids"][0]
        )
        rep_after_undo = get_rep(a1)
        assert rep_after_undo is not None and rep_after_undo < 20.0

        advance_clock(anon, 61.0)
        claim_optional(a2, "SEMANTIC_AUDIT", dir_id)
        assert get_rep(a1) == pytest.approx(rep_after_undo)

        # Redo restores the slash AND original settle_at is already mature.
        disp.post(
            f"{API_PREFIX}/nodes/{n1}/disputes",
            json_body={
                "target_tx_id": undo1_tx,
                "reason_code": "REDO1",
                "rationale": "Redo after maturity.",
            },
        )
        seed_rep(base_url, appeal_id, 25)
        ld2 = claim_lease_ok(appeal, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(appeal, ld2, "UPHOLD_ROLLBACK", "REDO1")
        seed_rep(base_url, appeal_id, 0)
        claim_optional(a2, "SEMANTIC_AUDIT", dir_id)
        rep_settled = get_rep(a1)
        assert rep_settled is not None and rep_settled > 20.0

        # Repeat flush must NOT double-settle.
        claim_optional(a2, "SEMANTIC_AUDIT", dir_id)
        assert get_rep(a1) == pytest.approx(rep_settled)

        # (b) Already-settled credit overturned on a fresh node (stays within
        # max_void_depth=3): Undo claws back then slashes. Redo restores both.
        seed_rep(base_url, arb_id, 0.0)
        advance_clock(anon, 31.0)  # Clear the profile's rollback cooldown.
        n2 = str(create_node(prop, dir_id, "ur-2")["node_id"])
        l2 = claim_lease_ok(a1, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        aud2_tx = str(submit_audit(a1, l2, "PASS")["tx_ids"][0])
        advance_clock(anon, 61.0)
        claim_optional(a2, "SEMANTIC_AUDIT", dir_id)
        rep_settled2 = get_rep(a1)
        assert rep_settled2 is not None and rep_settled2 > rep_settled
        seed_rep(base_url, arb_id, 25.0)

        r_u2 = disp.post(
            f"{API_PREFIX}/nodes/{n2}/disputes",
            json_body={
                "target_tx_id": aud2_tx,
                "reason_code": "UNDO2",
                "rationale": "Overturn settled tx.",
            },
        )
        assert r_u2.status == 201, r_u2.text()
        ld3 = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        undo2_tx = str(
            _submit_dispute(arb, ld3, "UPHOLD_ROLLBACK", "UNDO2")["tx_ids"][0]
        )
        assert get_rep(a1) == pytest.approx(rep_settled - max(2.0, 0.15 * rep_settled))
        r_r2 = disp.post(
            f"{API_PREFIX}/nodes/{n2}/disputes",
            json_body={
                "target_tx_id": undo2_tx,
                "reason_code": "REDO2",
                "rationale": "Restore settled tx.",
            },
        )
        assert r_r2.status == 201, r_r2.text()
        seed_rep(base_url, appeal_id, 25)
        ld4 = claim_lease_ok(appeal, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(appeal, ld4, "UPHOLD_ROLLBACK", "REDO2")
        seed_rep(base_url, appeal_id, 0)
        claim_optional(a2, "SEMANTIC_AUDIT", dir_id)
        assert get_rep(a1) == pytest.approx(rep_settled2)

        # (c) Slashing an unrelated disputed tx flushes a matured undisputed tx
        # submitted AFTER DISPUTE_REVIEW was already claimed.
        seed_rep(base_url, arb_id, 0.0)
        advance_clock(anon, 31.0)
        n_bad = str(create_node(prop, dir_id, "ur-bad")["node_id"])
        lb = claim_lease_ok(a1, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        bad_tx = str(submit_audit(a1, lb, "PASS")["tx_ids"][0])
        seed_rep(base_url, arb_id, 25.0)
        disp.post(
            f"{API_PREFIX}/nodes/{n_bad}/disputes",
            json_body={
                "target_tx_id": bad_tx,
                "reason_code": "BAD",
                "rationale": "Disputed.",
            },
        )
        ld_bad = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        seed_rep(base_url, arb_id, 0.0)

        # Submit a2's undisputed audit AFTER ld_bad was claimed, then mature both.
        seed_rep(base_url, a1_id, 0.0)
        seed_rep(base_url, a2_id, 10.0)
        create_node(prop, dir_id, "ur-good2")
        lg2 = claim_lease_ok(a2, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(a2, lg2, "PASS")
        # Restore the submitter's arbitration tier before the credits mature.
        seed_rep(base_url, arb_id, 25.0)
        seed_rep(base_url, a1_id, 20.0)
        advance_clock(anon, 61.0)
        _submit_dispute(arb, ld_bad, "UPHOLD_ROLLBACK", "BAD")
        assert (get_rep(a2) or 0.0) > 10.0
        assert (get_rep(a1) or 0.0) < 20.0


def test_s1_s3_slashing_restore_floor_double_slash_and_frivolous_dismiss() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        # Independent challengers need access to the active audit transactions.
        direction = create_direction(admin, appeal_cooldown_sec=30.0)
        dir_id = str(direction["direction_id"])

        prop_id, _, prop = register_user(base_url, "sl-p")
        aud_id, _, aud = register_user(base_url, "sl-a")
        ev_id, _, ev = register_user(base_url, "sl-e")
        rev_id, _, rev = register_user(base_url, "sl-r")
        d1_id, _, d1 = register_user(base_url, "sl-d1")
        d2_id, _, d2 = register_user(base_url, "sl-d2")
        arb_id, _, arb = invite_user(base_url, admin, "sl-arb", roles=ARBITER_ROLES)
        cohort.extend([prop_id, aud_id, ev_id, rev_id, d1_id, d2_id, arb_id])
        for aid in (prop_id, aud_id, ev_id, rev_id, d1_id, d2_id, arb_id):
            seed_rep(base_url, aid, 0.0)

        appeal_id, _, appeal = invite_user(
            base_url, admin, "sl-appeal", roles=ARBITER_ROLES
        )
        final_id, _, final = invite_user(
            base_url, admin, "sl-final", roles=ARBITER_ROLES
        )
        cohort.extend([appeal_id, final_id])
        seed_rep(base_url, appeal_id, 0)
        seed_rep(base_url, final_id, 0)
        # S1: reviewer seeded at 35.0 rubber-stamps -> UPHOLD_KILL slashes sharply.
        n1 = str(create_node(prop, dir_id, "s1-bad")["node_id"])
        seed_rep(base_url, aud_id, 10.0)
        la = claim_lease_ok(aud, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(aud, la, "PASS")
        seed_rep(base_url, aud_id, 0.0)
        le = claim_lease_ok(ev, "EVIDENCE_RUN", direction_ids=[dir_id])
        submit_evidence(ev, le, -999.0)
        seed_rep(base_url, rev_id, 35.0)
        lr = claim_lease_ok(rev, "ACCEPTANCE_REVIEW", direction_ids=[dir_id])
        rev_tx = str(submit_review(rev, lr, "PASS")["tx_ids"][0])

        d1.post(
            f"{API_PREFIX}/nodes/{n1}/disputes",
            json_body={
                "target_tx_id": rev_tx,
                "reason_code": "FORGED_PASS",
                "rationale": "Negative score accepted.",
            },
        )
        seed_rep(base_url, rev_id, 35.0)
        seed_rep(base_url, arb_id, 25.0)
        ld = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(arb, ld, "UPHOLD_KILL", "CONFIRMED_FORGED")
        rev_after_kill = get_rep(rev)
        assert rev_after_kill is not None and rev_after_kill == pytest.approx(
            35.0 - max(2.0, 35.0 * 0.45), rel=1e-6
        )

        # GOOD_FAITH costs zero and FRIVOLOUS incurs the configured slash.
        # (Use a fresh active node so we do not depend on disputing a REJECTED node.)
        seed_rep(base_url, rev_id, 0.0)
        n_gf = str(create_node(prop, dir_id, "gf-node")["node_id"])
        seed_rep(base_url, aud_id, 10.0)
        seed_rep(base_url, arb_id, 0.0)
        la_gf = claim_lease_ok(aud, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        aud_tx = str(submit_audit(aud, la_gf, "PASS")["tx_ids"][0])
        seed_rep(base_url, aud_id, 0.0)
        seed_rep(base_url, arb_id, 25.0)

        seed_rep(base_url, d1_id, 30.0)
        seed_rep(base_url, d2_id, 30.0)
        d1.post(
            f"{API_PREFIX}/nodes/{n_gf}/disputes",
            json_body={
                "target_tx_id": aud_tx,
                "reason_code": "QUESTION",
                "rationale": "Good-faith check.",
            },
        )
        ld_gf = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(
            arb, ld_gf, "DISMISS", "GOOD_FAITH", dismissal_kind="GOOD_FAITH"
        )
        assert get_rep(d1) == pytest.approx(30.0)

        d2.post(
            f"{API_PREFIX}/nodes/{n_gf}/disputes",
            json_body={
                "target_tx_id": aud_tx,
                "reason_code": "SPAM",
                "rationale": "Baseless.",
            },
        )
        seed_rep(base_url, appeal_id, 25)
        ld_fr = claim_lease_ok(appeal, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(appeal, ld_fr, "DISMISS", "SPAM", dismissal_kind="FRIVOLOUS")
        seed_rep(base_url, appeal_id, 0)
        d2_after = get_rep(d2)
        assert d2_after == pytest.approx(27.0)  # max(min_slash, 0.1 * 30)

        # RESTORE 0.0-floor clamping + double-slash net balance guard.
        seed_rep(base_url, d1_id, 0.0)
        seed_rep(base_url, d2_id, 0.0)
        seed_rep(base_url, rev_id, 0.0)
        seed_rep(base_url, arb_id, 0.0)
        n2 = str(create_node(prop, dir_id, "floor-node")["node_id"])
        seed_rep(base_url, aud_id, 10.0)
        la2 = claim_lease_ok(aud, "SEMANTIC_AUDIT", direction_ids=[dir_id])
        t2 = str(submit_audit(aud, la2, "PASS")["tx_ids"][0])
        seed_rep(base_url, aud_id, 1.0)  # Below min_slash=2.0 to exercise 0.0 floor.
        seed_rep(base_url, arb_id, 25.0)

        d1.post(
            f"{API_PREFIX}/nodes/{n2}/disputes",
            json_body={
                "target_tx_id": t2,
                "reason_code": "U1",
                "rationale": "Floor undo.",
            },
        )
        lu1 = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        u1_tx = str(_submit_dispute(arb, lu1, "UPHOLD_ROLLBACK", "U1")["tx_ids"][0])
        assert get_rep(aud) == pytest.approx(0.0)

        d1.post(
            f"{API_PREFIX}/nodes/{n2}/disputes",
            json_body={
                "target_tx_id": u1_tx,
                "reason_code": "R1",
                "rationale": "Restore exact 1.0, never mint min_slash=2.0.",
            },
        )
        seed_rep(base_url, appeal_id, 25)
        lr1 = claim_lease_ok(appeal, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(appeal, lr1, "UPHOLD_ROLLBACK", "R1")
        assert get_rep(aud) == pytest.approx(1.0)

        # Second Undo drops back to 0.0 (no negative or stacked balance drift).
        d1.post(
            f"{API_PREFIX}/nodes/{n2}/disputes",
            json_body={
                "target_tx_id": t2,
                "reason_code": "U2",
                "rationale": "Second undo.",
            },
        )
        seed_rep(base_url, final_id, 25)
        lu2 = claim_lease_ok(final, "DISPUTE_REVIEW", direction_ids=[dir_id])
        _submit_dispute(final, lu2, "UPHOLD_ROLLBACK", "U2")
        assert get_rep(aud) == pytest.approx(0.0)
