"""Acceptance timing, discoverability, and prospective configuration."""

import pytest
from v023._swarm import RUN
from v023.conftest import swarm as swarm


def frontier(s):
    return s.get("/directions/lab/frontier")["items"]


def test_redo_restarts_original_delay(swarm):
    s = swarm()
    s.direction(acceptance_finality_delay_sec=10, appeal_cooldown_sec=3)
    nid = s.accepted()
    assert not frontier(s)
    s.request(
        "PATCH", "/directions/lab/config", "admin", {"acceptance_finality_delay_sec": 0}
    )
    s.clock.advance(9)
    assert not frontier(s)
    s.clock.advance(1)
    assert frontier(s)[0]["node_id"] == nid
    undo = s.overturn(nid)
    assert undo in s.node(nid)["disputable_tx_ids"]
    s.overturn(nid, undo, actor="other", judge="appeal")
    s.clock.advance(9)
    assert not frontier(s)
    s.clock.advance(1)
    assert frontier(s)[0]["node_id"] == nid
    s.evidenced()
    s.vote("second")
    assert len(frontier(s)) == 2


def test_repin_delay_only(swarm):
    s = swarm()
    s.direction(acceptance_finality_delay_sec=5, appeal_cooldown_sec=1)
    parent = s.accepted()
    old = s.node(parent)
    s.clock.advance(5)
    child = s.accepted(parent=old)
    s.overturn(parent)
    s.clock.advance(1)
    s.vote("second")
    s.vote("third")
    body = {
        "parent_node_id": parent,
        "old_parent_tx_id": old["head_tx_id"],
        "new_parent_tx_id": s.node(parent)["head_tx_id"],
        "rationale": "Compatible.",
    }
    url = f"/nodes/{child}/repins"
    err = s.request("POST", url, "fresh", body, status=409)["error"]
    assert err["details"]["reason"] == "COOLING_OFF"
    s.clock.advance(5)
    s.request("POST", url, "fresh", body, status=201)


@pytest.mark.parametrize("pointer", ["bad", "/a~2", "/b~"])
def test_malformed_summary(swarm, pointer):
    res = swarm().direction(indexed_summary_pointers=[pointer], status=400)
    assert res["error"]["code"] == "SCHEMA_VALIDATION_FAILED"


def test_evidence_validation_and_graph(swarm):
    s = swarm()
    s.direction(indexed_summary_pointers=["/claim", "/notes/0"])
    nid = s.propose(payload={"claim": "x" * 128})
    s.audit()
    lease = s.claim("runner", RUN)
    for value in (["x" * 129], [{}]):
        res = s.submit(
            "runner",
            lease,
            status=400,
            evidence_payload={"primary_score": 1, "notes": value},
        )
        assert res["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    s.submit("runner", lease, evidence_payload={"primary_score": 1, "notes": ["hello"]})
    s.vote()
    for item in (
        s.node(nid),
        frontier(s)[0],
        s.get("/directions/lab/nodes")["items"][0],
        s.get("/directions/lab/graph")["nodes"][0],
    ):
        assert item["summaries"] == {"/claim": "x" * 128, "/notes/0": "hello"}
