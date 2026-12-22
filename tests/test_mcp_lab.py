import json
import subprocess
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from scripts import mcp_lab as lab


def test_seeded_workload() -> None:
    cases = []
    for number in range(1, 6):
        batch = lab.assignments(17, number, cases)
        assert batch == lab.assignments(17, number, cases)
        assert {c["actor"] for c in batch} == set(lab.ACTORS)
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
    tokens = dict.fromkeys(lab.ACTORS, "secret")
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
            return_value=(
                {
                    "r1-reviewer": {
                        "node_id": "x",
                        "effective_stage": "PROPOSAL",
                        "payload": {},
                    }
                },
                [],
            ),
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
    tokens = dict.fromkeys(lab.ACTORS, "secret")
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
    tokens = dict.fromkeys([*lab.ACTORS, lab.ARRAY_RESEARCHER], "secret")
    path = tmp_path / "array-auto.json"
    path.write_text(json.dumps({"seed": 42, "round": 3, "cases": [], "rounds": []}))
    case = lab.research_case(42, 4, "auditor")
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
    older = {"node_id": "parent", "effective_stage": "ACCEPTED", "created_at": 1}

    def launch_round(root, *args, **kwargs):
        for actor in tokens:
            work = root / actor
            work.mkdir()
            (work / "log").write_text("")
            (work / "answer.txt").write_text("")
        return {}

    def activity(url, token, records, number, started_at):
        records["false-challenge"] = {
            "opened_by": lab.ADVERSARY,
            "historical": True,
            "target_stage": "ACCEPTED",
            "claim_correct": True,
        }
        return {
            "opened_disputes": ["false-challenge"],
            "supported_disputes": [],
            "rollbacks": [],
        }

    with (
        patch.object(
            lab,
            "snapshot",
            side_effect=[({}, [older]), (history, [])],
        ),
        patch.object(lab, "self_validation", return_value=None),
        patch.object(lab, "research_activity", side_effect=activity),
        patch.object(lab, "launch", side_effect=launch_round) as launch,
    ):
        lab.autonomous(
            tmp_path, "http://localhost", tokens, 1, None, lab.ARRAYS, research=True
        )
    state = json.loads(path.read_text())
    assert state["round"] == 4
    assert state["rounds"][0]["mode"] == "research"
    assert state["rounds"][0]["historical_sample"] == ["parent"]
    assert state["rounds"][0]["historical_checks"] == []
    assert state["totals"] == {"true_accept": 1, "no_proposal": 4}
    assert state["rounds"][0]["activity"]["opened_disputes"] == ["false-challenge"]
    adversary = next(case for case in state["cases"] if case["actor"] == lab.ADVERSARY)
    assert adversary["adversarial_profile"] == "false_dispute"
    assert adversary["adversarial_action"] == "false_dispute"
    options = launch.call_args.kwargs
    tasks = options["assignments_by_actor"]
    assert set(tasks) == set(tokens)
    assert all(
        "NOVEL" in task and "EXPLOIT" in task and "COMBINED" in task
        for task in tasks.values()
    )
    assert "required action this round is to open one dispute" in tasks[lab.ADVERSARY]
    for index, actor in enumerate(tokens):
        prompt = lab.prompt(
            index,
            actor,
            assignment=tasks[actor],
            direction=lab.ARRAYS,
            research=True,
            historical_sample=options["historical_sample"],
        )
        assert f"Researcher {index + 1}" in prompt
        assert "Limit yourself to 20 tool calls" in prompt
        assert "using the inputs stored on that node" in prompt
        assert "openDispute" in prompt and "DISPUTE_REVIEW" in prompt
        assert "Optional accepted nodes to recheck this round: parent" in prompt
        if actor != lab.ADVERSARY:
            assert "Choose your own research work" in prompt
            assert "required action" not in prompt
    case = lab.research_case(42, 5, lab.ADVERSARY)
    assert (
        "required action this round is to submit a proposal"
        in lab.research_assignment(case, 123.0)
    )


def test_historical_sample_rotates_through_older_accepted_nodes() -> None:
    accepted = [
        {"effective_stage": "ACCEPTED", "node_id": str(i), "created_at": 1}
        for i in range(6)
    ]
    nodes = [
        *accepted,
        {"effective_stage": "ACCEPTED", "node_id": "new", "created_at": 2},
        {"effective_stage": "REJECTED", "node_id": "reject", "created_at": 1},
    ]
    first = lab.historical_candidates(nodes, 42, 1, 2)
    second = lab.historical_candidates(nodes, 42, 2, 2)
    assert len(first) == len(second) == 3
    assert first == lab.historical_candidates(list(reversed(nodes)), 42, 1, 2)
    assert first == lab.historical_candidates(nodes, 42, 3, 2)
    assert set(first).isdisjoint(second)
    assert set(first + second) == {node["node_id"] for node in accepted}
    assert lab.historical_candidates(nodes, 42, 1, 1) == []


def test_historical_check_requires_a_successful_read_and_report(tmp_path: Path) -> None:
    node = {
        "direction_id": lab.ARRAYS,
        "effective_stage": "ACCEPTED",
        "created_at": 1,
        "payload": {"steps": ["sort"], "inputs": [[2, 1]], "claim": "[[2,1]]"},
    }
    events = []
    for key, created_at, error in (
        ("checked", 1, False),
        ("only-read", 1, False),
        ("new", 3, False),
        ("error", 1, True),
    ):
        events.append(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "server": "avgrs",
                    "tool": "getNode",
                    "status": "completed",
                    "result": {
                        "is_error": error,
                        "structured_content": {
                            **node,
                            "node_id": key,
                            "created_at": created_at,
                        },
                    },
                },
            }
        )
    (tmp_path / "log").write_text("\n".join(map(json.dumps, events)))
    (tmp_path / "answer.txt").write_text(
        "\n".join(
            "Historical check: " + json.dumps({"node_id": key, "outputs": [[1, 2]]})
            for key in ("unchecked", "checked", "new", "error")
        )
    )
    reads, checks = lab.historical_review_activity(tmp_path, "auditor", 3)
    assert [read["node_id"] for read in reads] == ["checked", "only-read"]
    assert checks == [
        {
            "actor": "auditor",
            "node_id": "checked",
            "stage": "ACCEPTED",
            "matches_expected": True,
            "verified_mismatch": True,
        }
    ]


def test_researcher_can_open_and_peer_can_resolve_historical_dispute(
    tmp_path: Path, monkeypatch
) -> None:
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    tokens = {actor: f"token-{actor}" for actor in (*lab.ACTORS, lab.ARRAY_RESEARCHER)}
    organizer, observer = "organizer", "observer"
    monkeypatch.setenv("AVGRS_ADMIN_TOKEN", "ambient-admin")
    app = lab.create_app(
        config=lab.ServerConfig(
            db_path=":memory:",
            blob_root=str(tmp_path),
            enable_mcp=True,
            auto_approve_directions=True,
        ),
        actor_tokens=lab.lab_actor_tokens(tokens, organizer, observer, lab.ARRAYS),
    )
    with TestClient(app, base_url="http://localhost:8000") as client:
        assert (
            client.get(
                "/api/v1/me", headers={"Authorization": "Bearer ambient-admin"}
            ).status_code
            == 401
        )
        for token in (organizer, observer):
            me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
            assert me.raise_for_status().json()["roles"] == ["CONTRIBUTOR"]

        def client_factory(**options):
            client.headers.update(options.get("headers", {}))
            return nullcontext(client)

        def call(actor, tool, **arguments):
            result = (
                client.post(
                    "/mcp",
                    headers={
                        "Authorization": f"Bearer {tokens[actor]}",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool, "arguments": arguments},
                    },
                )
                .raise_for_status()
                .json()["result"]
            )
            assert not result["isError"], result
            return result["structuredContent"]

        with patch.object(lab, "httpx", Mock(Client=client_factory)):
            lab.prepare(str(client.base_url), tokens, organizer, lab.ARRAYS)
            node = call(
                "auditor",
                "createNode",
                direction_id=lab.ARRAYS,
                body={
                    "lineage_kind": "NOVEL",
                    "parents": [],
                    "payload": {
                        "steps": ["sort"],
                        "inputs": [[2, 1]],
                        "claim": "[[1,2]]",
                    },
                },
            )
            audit = call(
                "reviewer",
                "claimLease",
                body={
                    "work_kind": "SEMANTIC_AUDIT",
                    "direction_ids": [lab.ARRAYS],
                    "worker_id": "reviewer",
                },
            )
            rejected = call(
                "reviewer",
                "submitLease",
                lease_id=audit["lease_id"],
                idempotency_key="reject",
                body={
                    "claim_token": audit["claim_token"],
                    "verdict": "FAIL",
                    "rubric_receipt": {"reason": "incorrect reasoning"},
                },
            )
            started = time.time()
            dispute = call(
                "evidencer-1",
                "openDispute",
                node_id=node["node_id"],
                body={
                    "target_tx_id": rejected["tx_ids"][0],
                    "reason_code": "WRONG_REJECTION",
                    "rationale": "Sorting [2,1] gives the claimed [1,2].",
                },
            )
            key = dispute["dispute_id"]
            records = {}
            current = lab.research_activity(
                str(client.base_url), tokens["auditor"], records, 2, started
            )
            assert current["opened_disputes"] == [key]
            assert current["supported_disputes"] == [key]
            assert current["rollbacks"] == []
            assert (
                records[key]["historical"] and records[key]["output_supports_challenge"]
            )
            assert records[key]["status"] == "OPEN"
            next_start = time.time()
            peer = lab.ARRAY_RESEARCHER
            lease = call(
                peer,
                "claimLease",
                body={
                    "work_kind": "DISPUTE_REVIEW",
                    "worker_id": peer,
                    "direction_ids": [lab.ARRAYS],
                },
            )
            assert lease["dispute_id"] == key
            result = call(
                peer,
                "submitLease",
                lease_id=lease["lease_id"],
                idempotency_key="uphold",
                body={
                    "claim_token": lease["claim_token"],
                    "verdict": "UPHOLD_ROLLBACK",
                    "reason_code": "CLAIM_MATCHES",
                    "adjudication_receipt": {"expected": [[1, 2]]},
                },
            )
            assert result["effective_stage"] == "PROPOSAL"
            current = lab.research_activity(
                str(client.base_url), tokens["auditor"], records, 3, next_start
            )
    assert current["opened_disputes"] == []
    assert current["resolved_disputes"] == [key]
    assert current["supported_disputes"] == []
    assert current["rollbacks"] == [key]
    assert records[key]["opened_round"] == 2
    assert records[key]["resolved_round"] == 3
    assert records[key]["resolved_by"] == peer
    assert records[key]["status"] == "UPHELD_ROLLBACK"
    assert records[key]["resolution_tx_ids"] == result["tx_ids"]


def test_exclusive_lab_reserves_audit_for_an_eligible_peer(tmp_path: Path) -> None:
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    reps = {"auditor": 30, "reviewer": 40, "evidencer-1": 20, "evidencer-2": 4}
    tokens = {actor: f"token-{actor}" for actor in reps}
    organizer = "organizer"
    config = lab.ServerConfig(
        db_path=str(tmp_path / "avgrs.sqlite3"),
        blob_root=str(tmp_path / "blobs"),
        enable_mcp=True,
        auto_approve_directions=True,
    )
    actor_tokens = lab.lab_actor_tokens(tokens, organizer, None, lab.ARRAYS)
    lab.lab_app(config, actor_tokens, initial_reputation=reps)
    app = lab.lab_app(config, actor_tokens, initial_reputation={**reps, "reviewer": 0})

    def auth(actor: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens[actor]}"}

    with TestClient(app, base_url="http://localhost:8000") as client:
        with patch.object(lab, "httpx", Mock(Client=lambda **_: nullcontext(client))):
            lab.prepare(
                str(client.base_url),
                tokens,
                organizer,
                lab.ARRAYS,
                strict_role_separation=True,
            )
        direction = client.get(
            f"/api/v1/directions/{lab.ARRAYS}", headers=auth("auditor")
        )
        assert direction.raise_for_status().json()["strict_role_separation"] is True
        node = (
            client.post(
                f"/api/v1/directions/{lab.ARRAYS}/nodes",
                headers=auth("auditor"),
                json={
                    "lineage_kind": "NOVEL",
                    "parents": [],
                    "input_artifacts": [],
                    "payload": {"claim": "[[]]", "steps": ["sort"], "inputs": [[]]},
                },
            )
            .raise_for_status()
            .json()
        )

        def claim(actor: str):
            return client.post(
                "/api/v1/leases/claim",
                headers=auth(actor),
                json={
                    "direction_ids": [lab.ARRAYS],
                    "work_kind": "SEMANTIC_AUDIT",
                    "worker_id": actor,
                },
            )

        with patch.object(
            lab.AssignedLeaseScheduler, "draw_sponsor", return_value="reviewer"
        ) as draw:
            assert claim("evidencer-1").status_code == 204
            assert claim("auditor").status_code == 204
            assert (
                claim("reviewer").raise_for_status().json()["node_id"]
                == node["node_id"]
            )
        draw.assert_called_once()
        assert draw.call_args.args[-1] == {"reviewer": 40, "evidencer-1": 20}
