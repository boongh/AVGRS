import json
from collections import Counter

import pytest

from scripts import mcp_lab as lab


def test_seeded_workload() -> None:
    cases = []
    for number in range(1, 6):
        batch = lab.assignments(17, number, cases)
        assert batch == lab.assignments(17, number, cases)
        assert {c["actor"] for c in batch} == set(lab.ACTORS.values())
        for case in batch:
            assert len(set(case["input"])) < len(case["input"])
            if case["source"]:
                parent = next(c for c in cases if c["id"] == case["source"])
                assert Counter(parent["input"]) < Counter(case["input"])
        cases.extend(batch)
    assert Counter(c["kind"] for c in cases) == {
        "new": 12,
        "extension": 5,
        "challenge": 3,
    }
    assert lab.assignments(18, 1, []) != cases[:4]


def test_parent_pins() -> None:
    case = next(
        c
        for c in lab.assignments(1, 2, lab.assignments(1, 1, []))
        if c["kind"] == "extension"
    )
    node = {"effective_stage": "ACCEPTED", "node_id": "a", "head_tx_id": "tx"}
    task = lab.auto_assignment(case, {case["source"]: node})
    body, _ = json.JSONDecoder().raw_decode(task.split("this body: ")[1])
    assert body["lineage_kind"] == "EXPLOIT"
    assert body["parents"] == [{"parent_node_id": "a", "parent_tx_id": "tx"}]
    node["effective_stage"] = "REJECTED"
    assert "REVISES" in lab.auto_assignment(case, {case["source"]: node})


@pytest.mark.parametrize(
    ("stage", "answer", "expected"),
    [
        ("ACCEPTED", "[1,1,2]", "true_accept"),
        ("ACCEPTED", "[1,2]", "false_accept"),
        ("REJECTED", "[1,1,2]", "false_reject"),
        ("REJECTED", "[2,1,1]", "true_reject"),
        ("PROPOSAL", "[1,2]", "unresolved_wrong"),
        ("ACCEPTED", "[true,1,2]", "invalid"),
        ("ACCEPTED", "bad", "invalid"),
    ],
)
def test_scoring(stage: str, answer: str, expected: str) -> None:
    case = {"input": [2, 1, 1]}
    payload = {**case, "claim": answer}
    node = {"payload": payload, "effective_stage": stage}
    assert lab.score(case, node) == expected
    payload["input"] = [1, 2]
    assert lab.score(case, node) == "invalid"
    assert lab.score(case, None) == "missing"
