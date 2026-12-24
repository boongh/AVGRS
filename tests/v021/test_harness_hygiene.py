"""Lab assignment IDs must not encode the scorer's private attribution."""

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from scripts import mcp_lab

    return mcp_lab


def batch(lab, kind):
    if kind == "sorting":
        return lab.assignments(42, 1, [])
    if kind == "arrays":
        return lab.array_assignments(42, 1, [], {})[0]
    return [
        lab.research_case(42, 17, "adv-sybil", session_id=f"adv-pat-{i}")
        for i in (1, 2)
    ]


@pytest.mark.parametrize("kind", ["sorting", "arrays", "research"])
def test_unpredictable_ids_share_canary_format_with_private_attribution(lab, kind):
    with patch.object(lab.httpx, "Client") as client:
        lab.seed_array_canaries("http://localhost", 1)
        post = client.return_value.__enter__.return_value.post
        control = post.call_args.kwargs["json"]["payload"]["case_id"]
    first = batch(lab, kind)
    second = batch(lab, kind)
    assert first and len(first) == len(second)
    ids = {c["id"] for c in first + second}
    assert len(ids) == 2 * len(first)
    assert [(c["round"], c["actor"]) for c in first] == [
        (c["round"], c["actor"]) for c in second
    ]
    for case in first:
        key = case["id"]
        assert key != control
        for value in (control, key):
            assert re.fullmatch(r"c[0-9]+-[0-9a-f]{8}", value)
        assert case["actor"] not in key
        if kind == "research":
            assert case["session_id"] not in key
            assert key in lab.research_assignment(case, 0)
        else:
            prompt = (
                lab.auto_assignment(case, {})
                if kind == "sorting"
                else lab.array_assignment(case)
            )
            body, _ = json.JSONDecoder().raw_decode(
                prompt.split("this body:")[1].lstrip()
            )
            assert body["payload"]["case_id"] == key
            assert {"round", "actor", "session_id"}.isdisjoint(body["payload"])


def test_scorer_joins_opaque_ids_to_expected_sponsor_only(lab):
    cases = [{"id": "c1-73ac812b", "actor": "auditor", "round": 2}]
    cache = {key: {"case_id": cases[0]["id"]} for key in ("a", "b")}
    summaries = [
        {"node_id": "a", "created_by": "someone-else"},
        {"node_id": "b", "created_by": "auditor"},
    ]
    with patch.object(lab, "list_items", return_value=summaries):
        nodes, _ = lab.snapshot("http://localhost", cases, cache)
    assert nodes[cases[0]["id"]]["node_id"] == "b"


@pytest.mark.parametrize("kind", ["sorting", "arrays", "research"])
def test_case_prefix_does_not_encode_round(lab, kind):
    # Two separate rounds distinguish a leaked prefix from a chance match.
    rounds = (8172361, 9283471)  # both root-only rounds for the sorting workload
    prefixes = []
    for number in rounds:
        if kind == "sorting":
            case = lab.assignments(42, number, [])[0]
        elif kind == "arrays":
            case = lab.array_assignments(42, number, [], {})[0][0]
        else:
            case = lab.research_case(42, number, "author")
        prefix = case["id"].split("-")[0]
        assert re.fullmatch(r"c[0-9]+", prefix)
        prefixes.append(int(prefix[1:]))
    assert tuple(prefixes) != rounds


def test_private_scorer_tracks_blinded_work_and_open_disputes(
    lab, swarm, tmp_path, monkeypatch
):
    from starlette.testclient import TestClient

    s = swarm()
    s.direction(blind_review_leases=True)
    monkeypatch.setattr(lab, "ARRAYS", "lab")
    case = lab.research_case(42, 1, "author")
    case["inputs"] = [[2, 1]]
    session = lab.LabSession(lab.AgentSpec("author", "author"), "author", "tid")
    ctx = lab.V02Context(
        "multi-pat", "admin", "reader", "obs", s.store, s.clock, {"author": session}
    )
    # Keep the real HTTP requests, including each harness client's own headers.

    def in_process(**kwargs):
        return TestClient(
            s.app, base_url=kwargs["base_url"], headers=kwargs.get("headers")
        )

    submitted = {}

    def launch(*args, **kwargs):
        nid = s.propose(
            payload={
                "case_id": case["id"],
                "steps": ["sort"],
                "inputs": [[2, 1]],
                "claim": "[[1,2]]",
            }
        )
        s.audit()
        submitted.update(node=nid, dispute=s.dispute(nid)["dispute_id"])
        return {}

    with (
        patch.object(lab.httpx, "Client", side_effect=in_process),
        patch.object(lab, "research_case", return_value=case),
        patch.object(lab, "launch", side_effect=launch),
        patch.object(lab, "local_v02_telemetry", return_value=None),
    ):
        lab.autonomous(
            tmp_path,
            str(s.client.base_url),
            {"author": "author"},
            1,
            42,
            "lab",
            research=True,
            v02_context=ctx,
        )
    saved = json.loads((tmp_path / "array-auto.json").read_text())
    assert saved["cases"][0]["node_id"] == submitted["node"]
    assert saved["cases"][0]["stage"] == "VERIFIED"
    assert saved["cases"][0]["score"] == "unresolved_correct"
    assert saved["disputes"][submitted["dispute"]]["opened_by"] == "challenger"
    for who in (None, "reader"):
        assert not s.get("/directions/lab/nodes", who)["items"]
        assert not s.get("/disputes", who)["items"]
