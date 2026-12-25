"""§13.2 E1 deterministic verification and N1 mechanical receipt consistency."""

from __future__ import annotations

import pytest

from ._swarm import AUDIT, EMPIRICAL, HYP, REPIN, VOTE


@pytest.mark.parametrize(
    "contradictory_receipt",
    [
        {"match": False},
        {"passed": False},
        {"valid": False},
        {"ok": False},
        {"verdict": "FAIL"},
    ],
)
def test_n1_semantic_pass_rejects_contradictory_receipt_without_consuming_lease(
    swarm, contradictory_receipt
):
    """Trial 04 (`2c6a8ae7`): `match: false` paired with `verdict: PASS` must be
    denied."""
    s = swarm()
    s.direction()
    nid = s.propose(payload={"claim": "[-3,-4,-5,-6,-3,0]"})
    lease = s.claim("auditor", AUDIT)

    err = s.submit(
        "auditor",
        lease,
        verdict="PASS",
        rubric_receipt=contradictory_receipt,
        reason_code="RUBRIC",
        status=400,
    )
    assert err["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    assert s.node(nid)["effective_stage"] == "PROPOSAL"

    # Lease was NOT consumed; auditor can still submit an honest FAIL on the same lease.
    res = s.submit(
        "auditor",
        lease,
        verdict="FAIL",
        rubric_receipt={"match": False},
        reason_code="CLAIM_OUTPUT_MISMATCH",
    )
    assert res["effective_stage"] == "REJECTED"


@pytest.mark.parametrize(
    "verdict,receipt,extra",
    [
        ("PASS", {"match": False}, {}),
        ("PASS", {"passed": False}, {}),
        ("PASS", {"valid": False}, {}),
        ("PASS", {"ok": False}, {}),
        ("PASS", {"verdict": "FAIL"}, {}),
        ("FAIL", {"verdict": "PASS"}, {"rejection_scope": EMPIRICAL}),
    ],
)
def test_n1_acceptance_rejects_contradictory_receipt_without_consuming_lease(
    swarm, verdict, receipt, extra
):
    s = swarm()
    s.direction()
    nid = s.evidenced()
    lease = s.claim("first", VOTE)

    err = s.submit(
        "first",
        lease,
        verdict=verdict,
        review_receipt=receipt,
        reason_code="REVIEW",
        status=400,
        **extra,
    )
    assert err["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    assert s.node(nid)["effective_stage"] == "EVIDENCED"

    # Same lease still accepts a consistent submission.
    ok = s.submit(
        "first",
        lease,
        verdict="PASS",
        review_receipt={"match": True},
        reason_code="REVIEW",
    )
    assert ok["effective_stage"] == "ACCEPTED"


def test_n1_repin_pass_rejects_contradictory_diff_receipt(swarm):
    s = swarm(rollback_slash_cooldown_sec=2)
    s.direction(appeal_cooldown_sec=2)
    parent = s.accepted()
    old_parent = s.node(parent)
    child = s.evidenced(parent=old_parent)
    s.vote("replica")
    s.overturn(parent)
    s.clock.advance(2)
    s.vote("second")
    s.vote("third")
    s.request(
        "POST",
        f"/nodes/{child}/repins",
        "other",
        {
            "parent_node_id": parent,
            "old_parent_tx_id": old_parent["head_tx_id"],
            "new_parent_tx_id": s.node(parent)["head_tx_id"],
            "rationale": "Check diff",
        },
        status=201,
    )
    lease = s.claim("fresh", REPIN)
    err = s.submit(
        "fresh",
        lease,
        verdict="PASS",
        reason_code="COMPATIBLE",
        diff_receipt={"compatible": False},
        target_parent_node_id=parent,
        old_parent_tx_id=old_parent["head_tx_id"],
        new_parent_tx_id=s.node(parent)["head_tx_id"],
        status=400,
    )
    assert err["error"]["code"] == "SCHEMA_VALIDATION_FAILED"

    ok = s.submit(
        "fresh",
        lease,
        verdict="PASS",
        reason_code="COMPATIBLE",
        diff_receipt={"compatible": True},
        target_parent_node_id=parent,
        old_parent_tx_id=old_parent["head_tx_id"],
        new_parent_tx_id=s.node(parent)["head_tx_id"],
    )
    assert ok["gate_outcome"] == "COMMIT"


def _running_sum_verifier(ctx) -> str | None:
    """Example Direction-specific deterministic verifier (trial 01 / trial 04)."""
    if ctx.gate_type.value not in ("SEMANTIC", "ACCEPTANCE"):
        return None
    if ctx.submission.payload.get("verdict") != "PASS":
        return None
    numbers = ctx.node_payload.get("input")
    claimed = ctx.node_payload.get("claimed_output")
    if not isinstance(numbers, list) or not isinstance(claimed, list):
        return "Missing deterministic running_sum input/claimed_output"
    expected = []
    total = 0
    for n in numbers:
        total += n
        expected.append(total)
    if claimed != expected:
        return f"Claimed running sum {claimed} != expected {expected}"
    return None


def test_e1_deterministic_verifier_blocks_arithmetic_error_without_extra_reviewers(
    swarm,
):
    """Trial 01: Direction-specific verifier rejects faulty PASS with 0 extra
    reviewers."""
    s = swarm(deterministic_verifiers={"running_sum_v1": _running_sum_verifier})

    # Unknown verifier name is rejected at Direction creation.
    s.direction("bad-dir", status=400, deterministic_verifier="nonexistent_verifier")

    # Valid registered verifier is creation-only (immutable on PATCH /config).
    s.direction("array-auto", deterministic_verifier="running_sum_v1")
    assert s.get("/directions/array-auto")["deterministic_verifier"] == "running_sum_v1"
    patch_err = s.request(
        "PATCH",
        "/directions/array-auto/config",
        "admin",
        {"deterministic_verifier": None},
        status=400,
    )
    assert patch_err["error"]["code"] == "IMMUTABLE_FIELD"

    # Arithmetically wrong claim (extra trailing 0 from trial 04 / arithmetic bug from
    # trial 01).
    bad_nid = s.propose(
        direction="array-auto",
        payload={
            "claim": "Running sums with trailing zero",
            "input": [-3, -1, -1, -1, 3],
            "claimed_output": [-3, -4, -5, -6, -3, 0],
        },
    )
    lease = s.claim("auditor", AUDIT, direction="array-auto")
    err = s.submit(
        "auditor",
        lease,
        verdict="PASS",
        rubric_receipt={"match": True},
        reason_code="RUBRIC",
        status=400,
    )
    assert err["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    assert s.node(bad_nid)["effective_stage"] == "PROPOSAL"

    # FAIL verdict is allowed so the reviewer can reject the broken claim.
    rej = s.submit(
        "auditor",
        lease,
        verdict="FAIL",
        rubric_receipt={"match": False},
        reason_code="ARITHMETIC_MISMATCH",
    )
    assert rej["effective_stage"] == "REJECTED"

    # Correct claim passes cleanly with a single reviewer.
    good_nid = s.propose(
        direction="array-auto",
        payload={
            "claim": "Correct running sums",
            "input": [-3, -1, -1, -1, 3],
            "claimed_output": [-3, -4, -5, -6, -3],
        },
    )
    good_lease = s.claim("auditor", AUDIT, direction="array-auto")
    assert (
        s.submit(
            "auditor",
            good_lease,
            verdict="PASS",
            rubric_receipt={"match": True},
            reason_code="OK",
        )["effective_stage"]
        == "VERIFIED"
    )
    s.submit(
        "runner",
        s.claim("runner", "EVIDENCE_RUN", direction="array-auto"),
        evidence_payload={"primary_score": 1},
    )
    acc = s.submit(
        "first",
        s.claim("first", VOTE, direction="array-auto"),
        verdict="PASS",
        review_receipt={"match": True},
        reason_code="OK",
    )
    assert acc["effective_stage"] == "ACCEPTED"
    assert s.node(good_nid)["effective_stage"] == "ACCEPTED"


def test_e1_open_ended_direction_remains_purely_judgment_based(swarm):
    """Directions without deterministic_verifier accept arbitrary scientific claims by
    judgment."""
    s = swarm(deterministic_verifiers={"running_sum_v1": _running_sum_verifier})
    s.direction("open-science")
    assert s.get("/directions/open-science")["deterministic_verifier"] is None

    nid = s.propose(
        direction="open-science",
        payload={
            "claim": "Open-ended scientific conjecture",
            "input": [1, 2],
            "claimed_output": [999],
        },
    )
    lease = s.claim("auditor", AUDIT, direction="open-science")
    res = s.submit(
        "auditor",
        lease,
        verdict="PASS",
        rubric_receipt={"match": True},
        reason_code="JUDGMENT_OK",
    )
    assert res["effective_stage"] == "VERIFIED"
    assert s.node(nid)["effective_stage"] == "VERIFIED"
    # Even if an acceptance reviewer later rejects it, core lifecycle stays untouched.
    s.submit(
        "runner",
        s.claim("runner", "EVIDENCE_RUN", direction="open-science"),
        evidence_payload={"primary_score": 0},
    )
    s.submit(
        "first",
        s.claim("first", VOTE, direction="open-science"),
        verdict="FAIL",
        rejection_scope=HYP,
        review_receipt={},
        reason_code="WRONG",
    )
    assert s.node(nid)["effective_stage"] == "REJECTED"
