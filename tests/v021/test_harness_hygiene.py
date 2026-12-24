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
