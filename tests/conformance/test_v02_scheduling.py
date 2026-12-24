"""HTTP black-box conformance tests for v0.2 Tier 1 scheduling & blinding.

Covers blinding 404s (`SEMANTIC_AUDIT` + `ACCEPTANCE_REVIEW`), zero nodes / 10
actors, exclusive assignment (`200` vs `204`), `work_kind` queue independence,
capped release backoff, read-only non-`CONTRIBUTOR` `OPEN_DISPUTE`, sponsor-level
`429` proposal cap, exhausted-pool fail-closed `204`, `lease_until` precedence +
renew, unrenewed live lease non-rotation, `S4` cooldown, and `S5` fair-share
dequeue ordering.

ZERO `src/avgrs` imports, ZERO SQLite or filesystem access.
"""

from __future__ import annotations

import pytest

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    assert_error,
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
    invite_user,
    isolated_rep_cohort,
    register_user,
    require_v02_swarm,
    seed_rep,
    submit_audit,
    submit_evidence,
    submit_review,
)


def _register_cohort(
    base_url: str, cohort: list[str], count: int, prefix: str, rep: float = 20.0
) -> list[tuple[str, ApiClient]]:
    result: list[tuple[str, ApiClient]] = []
    for i in range(count):
        aid, _, cli = register_user(base_url, f"{prefix}-{i}")
        cohort.append(aid)
        seed_rep(base_url, aid, rep)
        result.append((aid, cli))
    return result


def test_blinding_masks_audit_and_acceptance_and_404s_direct_lookup() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin, blind_review_leases=True)
        dir_id = str(direction["direction_id"])
        workers = _register_cohort(base_url, cohort, 4, "blind", rep=20.0)
        creator_cli = workers[0][1]
        eligible = [c for _, c in workers[1:]]

        node = create_node(creator_cli, dir_id, "secret-blind-claim")
        real_id = str(node["node_id"])

        # Blinded SEMANTIC_AUDIT.
        aud_hits = claim_until_hit(eligible, "SEMANTIC_AUDIT", dir_id)
        assert len(aud_hits) == 1
        aud_cli, aud_lease = aud_hits[0]
        masked_aud_id = str(aud_lease["node_id"])
        assert masked_aud_id != real_id
        assert aud_lease.get("payload") == {"claim": "secret-blind-claim"}
        aud_node = aud_lease["node"]
        assert isinstance(aud_node, dict)
        assert aud_node.get("created_by") in (None, "")
        assert_not_found_on_node_and_events(aud_cli, masked_aud_id)

        receipt = submit_audit(aud_cli, aud_lease, "PASS")
        assert receipt["tx_ids"] == [] and receipt["submission_ref"]
        assert (
            admin.get(f"{API_PREFIX}/nodes/{real_id}").json_dict()["effective_stage"]
            == "VERIFIED"
        )

        # Evidence run (field-agnostic) by a distinct worker.
        ev_cli = next(c for c in eligible if c is not aud_cli)
        ev_lease = claim_lease_ok(ev_cli, "EVIDENCE_RUN", direction_ids=[dir_id])
        submit_evidence(ev_cli, ev_lease, 0.9)

        # Blinded ACCEPTANCE_REVIEW strips created_by and evidence actor_id.
        rev_hits = claim_until_hit(eligible, "ACCEPTANCE_REVIEW", dir_id)
        assert len(rev_hits) == 1
        rev_cli, rev_lease = rev_hits[0]
        masked_rev_id = str(rev_lease["node_id"])
        assert masked_rev_id != real_id
        rev_node = rev_lease["node"]
        assert isinstance(rev_node, dict)
        assert rev_node.get("created_by") in (None, "")
        assert rev_node.get("payload") == {"claim": "secret-blind-claim"}
        attestations = rev_node.get("evidence_attestations", [])
        assert isinstance(attestations, list) and attestations
        assert all(not att.get("actor_id") for att in attestations)
        assert_not_found_on_node_and_events(rev_cli, masked_rev_id)


def test_zero_nodes_ten_actors_and_exclusive_assignment() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        actors = _register_cohort(base_url, cohort, 10, "excl", rep=20.0)

        # Zero nodes: all 10 actors get 204, yet proposals stay open.
        for idx, (_, cli) in enumerate(actors):
            assert (
                claim_optional(cli, "SEMANTIC_AUDIT", dir_id, worker_id=f"z-{idx}")
                is None
            )
        creator_id, creator = actors[0]
        created = create_node(creator, dir_id, "solo")
        assert created["effective_stage"] == "PROPOSAL"

        # Exclusive assignment: exactly 1 of 9 eligible gets 200; creator gets 204.
        assert claim_optional(creator, "SEMANTIC_AUDIT", dir_id) is None
        eligible = [cli for aid, cli in actors[1:] if aid != creator_id]
        hits = claim_until_hit(eligible, "SEMANTIC_AUDIT", dir_id)
        assert len(hits) == 1
        winner, lease = hits[0]
        submit_audit(winner, lease, "PASS")
        assert claim_optional(winner, "SEMANTIC_AUDIT", dir_id) is None


def test_work_kind_queue_independence() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        actors = _register_cohort(base_url, cohort, 5, "indep", rep=20.0)
        creator = actors[0][1]
        eligible = [c for _, c in actors[1:]]

        n1 = str(create_node(creator, dir_id, "one")["node_id"])

        aud_cli, aud_lease = claim_until_hit(eligible, "SEMANTIC_AUDIT", dir_id)[0]
        submit_audit(aud_cli, aud_lease, "PASS")
        ev_cli = next(c for c in eligible if c is not aud_cli)
        ev_lease = claim_lease_ok(ev_cli, "EVIDENCE_RUN", direction_ids=[dir_id])
        submit_evidence(ev_cli, ev_lease, 1.0)

        rev_cli, rev_lease = claim_until_hit(eligible, "ACCEPTANCE_REVIEW", dir_id)[0]
        assert str(rev_lease["node_id"]) == n1

        # Completing an unrelated SEMANTIC_AUDIT must not disturb rev_lease.
        create_node(creator, dir_id, "two")
        other_hits = claim_until_hit(eligible, "SEMANTIC_AUDIT", dir_id)
        assert len(other_hits) == 1
        oa, oc = other_hits[0]
        submit_audit(oa, oc, "PASS")
        renew = rev_cli.post(
            f"{API_PREFIX}/leases/{rev_lease['lease_id']}/renew",
            json_body={"claim_token": rev_lease["claim_token"], "extend_sec": 60.0},
        )
        assert renew.status == 200, renew.text()


def test_release_backoff_is_capped_and_hides_item_during_cap() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        actors = _register_cohort(base_url, cohort, 4, "bk", rep=0.0)
        seed_rep(base_url, actors[1][0], 20.0)
        create_node(actors[0][1], dir_id, "bk-node")
        aud = claim_lease_ok(actors[1][1], "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(actors[1][1], aud, "PASS")

        ev = claim_lease_ok(actors[3][1], "EVIDENCE_RUN", direction_ids=[dir_id])
        now = float(get_clock(anon)["now"])
        rel = actors[3][1].post(
            f"{API_PREFIX}/leases/{ev['lease_id']}/release",
            json_body={
                "claim_token": ev["claim_token"],
                "reason": "infra_oom",
                "retry_after_sec": 99999.0,
            },
        )
        assert rel.status == 200, rel.text()
        available_at = float(rel.json_dict()["available_at"])
        # Swarm profile configures max_release_backoff_sec=30.0.
        assert available_at == pytest.approx(now + 30.0, abs=1.0)
        # Conformance: another evidencer still sees 204 during backoff.
        assert claim_optional(actors[2][1], "EVIDENCE_RUN", dir_id) is None
        advance_clock(anon, 31.0)
        assert claim_optional(actors[2][1], "EVIDENCE_RUN", dir_id) is not None


def test_readonly_non_contributor_zero_rep_can_open_dispute() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        actors = _register_cohort(base_url, cohort, 2, "whistle", rep=0.0)
        seed_rep(base_url, actors[1][0], 20.0)
        reader_id, _, reader = invite_user(base_url, admin, "reader", roles=())
        cohort.append(reader_id)
        seed_rep(base_url, reader_id, 0.0)

        node = create_node(actors[0][1], dir_id, "bad")
        aud = claim_lease_ok(actors[1][1], "SEMANTIC_AUDIT", direction_ids=[dir_id])
        tx_id = str(submit_audit(actors[1][1], aud, "PASS")["tx_ids"][0])

        disp = reader.post(
            f"{API_PREFIX}/nodes/{node['node_id']}/disputes",
            json_body={
                "target_tx_id": tx_id,
                "reason_code": "ZERO_REP_FLAG",
                "rationale": "Read-only actor at rep=0 spotted an issue.",
            },
        )
        assert disp.status == 201, disp.text()
        assert disp.json_dict()["opened_by"] == reader_id


def test_sponsor_level_proposal_admission_cap_returns_429() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        a1_id, _, a1 = register_user(base_url, "cap-a")
        a2_id, _, a2 = register_user(base_url, "cap-b")
        cohort.extend([a1_id, a2_id])

        # Second PAT under the same sponsor shares max_active_proposals_per_sponsor=2.
        bot_resp = a1.post(f"{API_PREFIX}/me/tokens", json_body={"label": "cap-bot"})
        assert bot_resp.status == 201, bot_resp.text()
        a1_bot = ApiClient(base_url, token=str(bot_resp.json_dict()["token"]))

        create_node(a1, dir_id, "p1")
        create_node(a1_bot, dir_id, "p2")
        assert_error(
            a1_bot.post(
                f"{API_PREFIX}/directions/{dir_id}/nodes",
                json_body={
                    "lineage_kind": "NOVEL",
                    "parents": [],
                    "payload": {"claim": "p3"},
                },
                idem_key=idempotency_key("cap-p3"),
            ),
            429,
            "RATE_LIMITED",
        )
        # Distinct sponsor is unaffected.
        other = create_node(a2, dir_id, "other-p1")
        assert other["effective_stage"] == "PROPOSAL"


def test_exhausted_eligibility_pool_fails_closed_no_silent_relaxation() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=False) as cohort:
        direction = create_direction(admin, role_separation_mode="STRICT_NODE")
        dir_id = str(direction["direction_id"])
        solo_id, _, solo = register_user(base_url, "solo")
        cohort.append(solo_id)
        seed_rep(base_url, solo_id, 20.0)
        bot_resp = solo.post(f"{API_PREFIX}/me/tokens", json_body={"label": "solo-bot"})
        assert bot_resp.status == 201, bot_resp.text()
        solo_bot = ApiClient(base_url, token=str(bot_resp.json_dict()["token"]))

        create_node(solo, dir_id, "only-node")
        assert claim_optional(solo, "SEMANTIC_AUDIT", dir_id) is None
        assert claim_optional(solo_bot, "SEMANTIC_AUDIT", dir_id) is None

        adm_node = create_node(admin, dir_id, "admin-node")
        adm_node_id = str(adm_node["node_id"])
        try:
            first_adm = claim_optional(admin, "SEMANTIC_AUDIT", dir_id)
            if first_adm is not None:
                assert str(first_adm["node_id"]) != adm_node_id
            assert claim_optional(admin, "SEMANTIC_AUDIT", dir_id) is None
        finally:
            # Close admin's proposal so global admin active-proposal cap stays clean.
            cleanup = claim_optional(solo, "SEMANTIC_AUDIT", dir_id)
            if cleanup is not None and str(cleanup["node_id"]) == adm_node_id:
                submit_audit(solo, cleanup, "FAIL")


def test_lease_until_precedence_renew_and_unrenewed_live_non_rotation() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        actors = _register_cohort(base_url, cohort, 3, "prec", rep=20.0)
        creator = actors[0][1]
        eligible = [actors[1][1], actors[2][1]]

        # 1. Renew extends lease_until past initial 60s deadline (<= stage_deadline).
        create_node(creator, dir_id, "prec-renew")
        holder, lease = claim_until_hit(
            eligible, "SEMANTIC_AUDIT", dir_id, requested_ttl_sec=60.0
        )[0]
        other = eligible[1] if holder is eligible[0] else eligible[0]
        initial_until = float(lease["lease_until"])
        advance_clock(anon, 40.0)
        renew = holder.post(
            f"{API_PREFIX}/leases/{lease['lease_id']}/renew",
            json_body={"claim_token": lease["claim_token"], "extend_sec": 180.0},
        )
        assert renew.status == 200, renew.text()
        renewed_until = float(renew.json_dict()["lease_until"])
        assert renewed_until > initial_until
        advance_clock(anon, 30.0)
        assert claim_optional(other, "SEMANTIC_AUDIT", dir_id) is None

        # Past renewed lease_until, late submit fails with 409.
        now = float(get_clock(anon)["now"])
        advance_clock(anon, max(0.0, renewed_until - now + 1.0))
        late = holder.post(
            f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
            json_body={
                "claim_token": lease["claim_token"],
                "payload": {"verdict": "PASS", "rubric_receipt": {"checked": True}},
            },
            idem_key=idempotency_key("late-sub"),
        )
        assert late.status == 409, late.text()
        assert late.json_dict()["error"]["code"] in {
            "LEASE_EXPIRED",
            "STAGE_INVALIDATED",
        }

        # 2. Unrenewed live CLAIMED lease (180s) stays held past assignment_ttl (60s).
        dir2_id = str(create_direction(admin)["direction_id"])
        create_node(creator, dir2_id, "prec-live")
        live_holder, live_lease = claim_until_hit(
            eligible, "SEMANTIC_AUDIT", dir2_id, requested_ttl_sec=180.0
        )[0]
        live_other = eligible[1] if live_holder is eligible[0] else eligible[0]
        advance_clock(anon, 61.0)
        assert float(live_lease["lease_until"]) > float(get_clock(anon)["now"])
        assert claim_optional(live_other, "SEMANTIC_AUDIT", dir2_id) is None


def test_s4_appeal_cooldown_blocks_race_to_seal_after_rollback() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(
            admin, role_separation_mode="STRICT_NODE", appeal_cooldown_sec=90.0
        )
        dir_id = str(direction["direction_id"])
        workers = _register_cohort(base_url, cohort, 6, "s4", rep=0.0)
        arb_id, _, arb = invite_user(base_url, admin, "s4-arb", roles=ARBITER_ROLES)
        cohort.append(arb_id)
        seed_rep(base_url, arb_id, 0.0)

        node = create_node(workers[0][1], dir_id, "honest")
        node_id = str(node["node_id"])
        seed_rep(base_url, workers[1][0], 20.0)
        la = claim_lease_ok(workers[1][1], "SEMANTIC_AUDIT", direction_ids=[dir_id])
        submit_audit(workers[1][1], la, "PASS")
        seed_rep(base_url, workers[1][0], 0.0)
        le = claim_lease_ok(workers[2][1], "EVIDENCE_RUN", direction_ids=[dir_id])
        submit_evidence(workers[2][1], le, 1.0)
        seed_rep(base_url, workers[3][0], 20.0)
        lr = claim_lease_ok(workers[3][1], "ACCEPTANCE_REVIEW", direction_ids=[dir_id])
        acc_tx = str(submit_review(workers[3][1], lr, "PASS")["tx_ids"][0])

        workers[4][1].post(
            f"{API_PREFIX}/nodes/{node_id}/disputes",
            json_body={
                "target_tx_id": acc_tx,
                "reason_code": "ROLLBACK_ATTEMPT",
                "rationale": "Try to seal rollback.",
            },
        )
        seed_rep(base_url, arb_id, 25.0)
        ld = claim_lease_ok(arb, "DISPUTE_REVIEW", direction_ids=[dir_id])
        undo = arb.post(
            f"{API_PREFIX}/leases/{ld['lease_id']}/submit",
            json_body={
                "claim_token": ld["claim_token"],
                "verdict": "UPHOLD_ROLLBACK",
                "reason_code": "ROLLBACK",
                "adjudication_receipt": {"ok": True},
            },
            idem_key=idempotency_key("s4-undo"),
        )
        assert undo.status == 200, undo.text()
        seed_rep(base_url, arb_id, 0.0)
        # Neither the overturned reviewer nor the opener can test the time boundary.
        seed_rep(base_url, workers[5][0], 20.0)
        assert claim_optional(workers[5][1], "ACCEPTANCE_REVIEW", dir_id) is None
        advance_clock(anon, 91.0)
        assert claim_optional(workers[5][1], "ACCEPTANCE_REVIEW", dir_id) is not None


def test_s5_fair_share_serves_solo_ahead_of_high_backlog_lab() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    with isolated_rep_cohort(base_url, admin, pause_admin=True) as cohort:
        direction = create_direction(admin)
        dir_id = str(direction["direction_id"])
        lab_id, _, lab = register_user(base_url, "s5-lab")
        solo_id, _, solo = register_user(base_url, "s5-solo")
        aud_id, _, auditor = register_user(base_url, "s5-aud")
        cohort.extend([lab_id, solo_id, aud_id])
        seed_rep(base_url, lab_id, 0.0)
        seed_rep(base_url, solo_id, 0.0)
        seed_rep(base_url, aud_id, 20.0)

        # Swarm profile caps active proposals per sponsor at 2: lab fills its quota.
        lab_nodes = {
            str(create_node(lab, dir_id, f"lab-{i}")["node_id"]) for i in range(2)
        }
        advance_clock(anon, 1.0)
        solo_node = str(create_node(solo, dir_id, "solo")["node_id"])

        seen: list[str] = []
        for _ in range(2):
            lease = claim_lease_ok(auditor, "SEMANTIC_AUDIT", direction_ids=[dir_id])
            seen.append(str(lease["node_id"]))
            submit_audit(auditor, lease, "PASS")
        assert seen[0] == solo_node
        assert len(set(seen) & lab_nodes) == 1
