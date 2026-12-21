import json
import subprocess
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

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


def test_partial_failure_and_retry(tmp_path: Path) -> None:
    tokens = dict.fromkeys(lab.ACTORS.values(), "secret")
    all_failed = dict.fromkeys(tokens, "identity")
    results = [
        {"reviewer": "identity", "auditor": "timeout"},
        {"reviewer": "identity"},
        {"reviewer": "identity"},
        {},
        all_failed,
        all_failed,
    ]
    with (
        patch.object(
            lab,
            "snapshot",
            return_value={
                "r1-reviewer": {
                    "node_id": "x",
                    "effective_stage": "PROPOSAL",
                    "payload": {},
                }
            },
        ),
        patch.object(lab, "self_validation", return_value=None),
        patch.object(lab, "launch", side_effect=results) as launch,
    ):
        lab.autonomous(tmp_path, "http://localhost", tokens, 10, 42)
    cases = json.loads((tmp_path / "auto.json").read_text())["cases"]
    assert len(cases) == 12
    assert cases[0]["attempts"] == ["timeout"]
    assert cases[2]["attempts"] == ["identity", "identity"]
    assert cases[6]["attempts"] == ["identity", "ok"]
    retry = launch.call_args_list[1].kwargs["assignments_by_actor"]
    assert list(retry) == ["reviewer"]
    assert "Do not create" in retry["reviewer"]


def test_diagnostic_and_timeout(tmp_path: Path) -> None:
    tokens = dict.fromkeys(lab.ACTORS.values(), "secret")
    proc = Mock(returncode=0)
    proc.wait.side_effect = [subprocess.TimeoutExpired("codex", 900), 0, 0]

    def start(*args, **kwargs):
        kwargs["stdout"].write(
            b'{"item":{"type":"mcp_tool_call","tool":"getMe","error":"secret"}}\n'
        )
        return proc

    logs = tmp_path / "logs"
    with (
        patch.object(lab.shutil, "which", return_value="codex"),
        patch.object(lab.subprocess, "Popen", side_effect=start),
    ):
        failed = lab.launch(
            tmp_path,
            "http://localhost",
            tokens,
            set(),
            assignments_by_actor={"auditor": "test", "reviewer": "test"},
            diagnostics=logs,
        )
    assert failed == {"auditor": "timeout", "reviewer": "identity"}
    proc.kill.assert_called_once()
    report = (logs / "reviewer.json").read_text()
    assert "secret" not in report
    assert json.loads(report)["events"] == [
        {"tool": "getMe", "error": True, "completed": False}
    ]


def test_self_validation() -> None:
    lease = dict(
        node_id="x",
        actor_id="auditor",
        lease_id="1",
        work_kind="SEMANTIC_AUDIT",
        completed=True,
    )
    leases = [lease, dict(lease, actor_id="reviewer"), dict(lease, completed=False)]
    with patch.object(lab, "list_items", return_value=leases):
        result = lab.self_validation(
            "http://localhost", "secret", [{"actor": "auditor", "node_id": "x"}]
        )
    assert result["completed"] == 2
    assert result["self_count"] == 1
    assert result["events"][0]["lease_id"] == "1"


def test_array_workload_builds_from_accepted_parents() -> None:
    history, nodes = [], {}
    for round_number, expected in enumerate(
        [
            ["keep-positive", "sort", "negate"],
            ["sort-positives"],
            ["take-two"],
            ["negate-selected", "negate-selected"],
        ],
        1,
    ):
        batch, _ = lab.array_assignments(42, round_number, history, nodes)
        assert [case["pipeline"] for case in batch] == expected
        for case in batch:
            _, parent_names = lab.ARRAY_PIPELINES[case["pipeline"]]
            assert case["parents"] == [
                {"parent_node_id": name, "parent_tx_id": f"accepted-{name}"}
                for name in parent_names
            ]
            steps = case["steps"]
            if case["reverse"]:
                steps = ["negate", *steps[:-1]]
            outputs = [
                lab.apply_array_steps(values, steps) for values in case["inputs"]
            ]
            node = {
                "node_id": case["pipeline"],
                "head_tx_id": f"accepted-{case['pipeline']}",
                "effective_stage": "ACCEPTED",
                "lineage_kind": case["lineage_kind"],
                "parents": case["parents"],
                "payload": {
                    "steps": case["steps"],
                    "inputs": case["inputs"],
                    "claim": json.dumps(outputs),
                },
            }
            assert lab.array_score(case, node) == (
                "false_accept" if case["reverse"] else "true_accept"
            )
            if case["pipeline"] == "negate-selected":
                assert outputs[0] == ([1, 2] if case["reverse"] else [-1, -3])
            nodes[case["id"]] = node
        history.extend(batch)
        if round_number == 1:
            root = nodes[batch[0]["id"]]
            root["effective_stage"] = "PROPOSAL"
            waiting, blocked = lab.array_assignments(42, 2, history, nodes)
            assert not waiting
            assert "sort-positives" in blocked
            root["effective_stage"] = "ACCEPTED"
    assert lab.array_assignments(42, 5, history, nodes) == ([], [])


def test_array_retry_rotates_after_rejection_and_missing_proposal() -> None:
    history, _ = lab.array_assignments(42, 1, [], {})
    nodes = {
        case["id"]: {
            "effective_stage": "REJECTED"
            if case["pipeline"] == "keep-positive"
            else "PROPOSAL"
        }
        for case in history
    }
    retry, _ = lab.array_assignments(42, 2, history, nodes)
    assert [(case["pipeline"], case["actor"]) for case in retry] == [
        ("keep-positive", "evidencer-1")
    ]
    history.extend(retry)
    retry, _ = lab.array_assignments(42, 3, history, nodes)
    assert [(case["pipeline"], case["actor"]) for case in retry] == [
        ("keep-positive", "reviewer")
    ]
    history.extend(retry)
    retry, _ = lab.array_assignments(42, 4, history, nodes)
    assert [case["actor"] for case in retry] == ["auditor"]


def test_research_resumes_array_history_and_scores_agent_choices(
    tmp_path: Path,
) -> None:
    tokens = dict.fromkeys(lab.ACTORS.values(), "secret")
    path = tmp_path / "array-auto.json"
    path.write_text(json.dumps({"seed": 42, "round": 3, "cases": [], "rounds": []}))
    case = lab.research_case(42, 4, "auditor", "")
    steps = ["keep-positive", "reverse"]
    parent = {"node_id": "parent", "payload": {"steps": steps[:1]}}
    child = {
        "node_id": "child",
        "effective_stage": "ACCEPTED",
        "lineage_kind": "EXPLOIT",
        "parents": [{"parent_node_id": "parent", "parent_tx_id": "accepted"}],
        "payload": {
            "steps": steps,
            "inputs": case["inputs"],
            "claim": json.dumps(
                [lab.apply_array_steps(a, steps) for a in case["inputs"]]
            ),
        },
    }
    assert lab.research_score(case, child, {"parent": parent}) == "true_accept"
    assert lab.research_score(case, child, {}) == "invalid"
    history = {"r1-auditor": parent, case["id"]: child}
    with (
        patch.object(
            lab,
            "snapshot",
            side_effect=[{"pending": {"effective_stage": "EVIDENCED"}}, history],
        ),
        patch.object(lab, "self_validation", return_value=None),
        patch.object(lab, "launch", return_value={}) as launch,
    ):
        lab.autonomous(
            tmp_path, "http://localhost", tokens, 1, None, lab.ARRAYS, research=True
        )
    state = json.loads(path.read_text())
    assert state["round"] == 4
    assert state["rounds"][0]["mode"] == "research"
    assert state["totals"] == {"true_accept": 1, "no_proposal": 3}
    tasks = launch.call_args.kwargs["assignments_by_actor"]
    assert all(
        "NOVEL" in task and "EXPLOIT" in task and "COMBINED" in task
        for task in tasks.values()
    )
    assert "deliberately submit an incorrect output" in tasks["evidencer-2"]


def test_empty_backlog_reserves_rotating_structural_proposals() -> None:
    actors = list(lab.ACTORS.values())
    nodes = {
        name: {
            "node_id": name,
            "head_tx_id": f"tx-{name}",
            "effective_stage": "ACCEPTED",
            "payload": {"steps": [name]},
        }
        for name in ("sort", "negate")
    }
    slots = lab.research_slots(actors, 1, nodes)
    assert slots["auditor"]["kind"] == "EXPLOIT"
    assert slots["evidencer-1"]["kind"] == "COMBINED"
    example = slots["evidencer-1"]["examples"][0]
    assert example["steps"] == ("sort", "negate")
    assert example["parents"] == [
        {"parent_node_id": name, "parent_tx_id": f"tx-{name}"}
        for name in ("sort", "negate")
    ]
    assert set(lab.research_slots(actors, 2, nodes)) == {"evidencer-1", "reviewer"}
    case = lab.research_case(42, 1, "auditor", "")
    case["proposal_slot"] = slots["auditor"]
    assert lab.research_score(case, None, {}) == "missing"
    task = lab.research_assignment(case)
    assert "Submit one proposal before claiming validation work" in task
    prompt = lab.prompt(0, "auditor", assignment=task, direction=lab.ARRAYS)
    assert "Researcher 1" in prompt and "Limit yourself to 20 tool calls" in prompt
    assert "using the inputs stored on that node" in prompt
    assert all(
        slot["kind"] == "NOVEL" for slot in lab.research_slots(actors, 1, {}).values()
    )
    nodes["sort"]["effective_stage"] = "EVIDENCED"
    assert lab.research_slots(actors, 1, nodes) == {}
