"""Run the API-key launcher against a simulated provider and a simulated GPU result."""

import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import httpx
import pytest

from avgrs_workspace.tools import api_workflow

WORKSPACE = Path(__file__).resolve().parents[1] / "avgrs_workspace"
CANDIDATE = "from src.interface import BaseLearner\n\n\nclass Candidate(BaseLearner):\n    value = {}\n"
KEY_NAME = "AVGRS_TEST_PROVIDER_KEY"
KEY = "fixture-secret-for-http-only"
SECOND_KEY_NAME = "AVGRS_TEST_SECOND_PROVIDER_KEY"
SECOND_KEY = "fixture-second-secret-for-http-only"


def model_choice(content, *, calls=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message}


def provider_reply(payload, openrouter):
    messages = payload["messages"]
    transcript = "\n".join(message.get("content") or "" for message in messages)
    assert KEY not in transcript
    tool_names = {tool["function"]["name"] for tool in payload.get("tools", [])}
    fields = payload["response_format"]["json_schema"]["schema"]["properties"]
    if "search_experiments" in tool_names:
        if "Return ok as true without calling a tool." not in transcript and not any(
            message["role"] == "tool" for message in messages
        ):
            query = "AVGRS_PROBE" if "AVGRS_PROBE" in transcript else "replay"
            return model_choice(None, calls=[{
                "id": "lookup-1", "type": "function",
                "function": {"name": "search_experiments", "arguments": json.dumps({"query": query})},
            }])

    if "ok" in fields:
        answer = {"ok": True}
    elif "hypothesis_markdown" in fields:
        assert tool_names == {
            "search_experiments",
            "get_literature_context",
            "search_external_literature",
            "fetch_html_pages", "read_tool_page",
        }
        slot = json.loads(re.search(r"^Assigned slot: (.+)$", transcript, re.MULTILINE)[1])
        title = "Memory replay" if slot["slot_index"] == 1 else "Gradient projection"
        answer = {
            "title": title, "hypothesis": title, "hypothesis_markdown": "# " + title,
            "rationale": "Test the assigned direction", "parent_exp_id": slot["primary_exp_id"],
            "secondary_parent_exp_id": slot["secondary_exp_id"], "relation": slot["relation"],
            "lit_ids": [], "new_literature": [], "literature_links": [], "mechanism_tags": [],
        }
    elif "files" in fields:
        assert tool_names == {"fetch_html_pages", "read_tool_page"}
        ids = set(re.findall(r"\[AVGRS_EXP_ID: (exp_\d+)\]", transcript))
        assert len(ids) == 1, "worker conversations must be isolated"
        first = ids == {"exp_0001"}
        previous = any(message["role"] == "assistant" for message in messages)
        # Make the first worker fail the AST gate once and repair on its second turn.
        source = "broken =\n" if first and not previous else CANDIDATE.format(1 if first else 2)
        answer = {"summary": "Candidate edit", "files": [{"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": source}]}
    elif "approved" in fields:
        assert "+    value = " in transcript
        assert tool_names == {"read_review_source", "read_tool_page"}
        first = "exp_0001" in transcript
        if first:
            if messages[-1]["role"] != "tool":
                return model_choice(None, calls=[{
                    "id": "source-1", "type": "function",
                    "function": {"name": "read_review_source", "arguments": json.dumps({
                        "revision": "seed", "path": "src/candidate.py", "start_line": 5, "end_line": 5,
                    })},
                }])
            source = json.loads(messages[-1]["content"])
            assert source["text"] == "5:     value = 0" and source["commit"] in transcript
        decision = True if first else (False if not openrouter else "true")
        answer = {"approved": decision, "reason": "Fixture verifier decision"}
    else:
        assert "writeup_markdown" in fields
        answer = {"writeup_markdown": "# Observations", "literature": [], "literature_links": []}
    return model_choice(json.dumps(answer))


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "avgrs"
    shutil.copytree(WORKSPACE / "tools", root / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(WORKSPACE / ".agents" / "agents", root / ".agents" / "agents")
    baseline = root / "workspace"
    (baseline / "src").mkdir(parents=True)
    (baseline / "tests").mkdir()
    (baseline / "src/interface.py").write_text("class BaseLearner:\n    pass\n", encoding="utf-8")
    (baseline / "src/candidate.py").write_text(CANDIDATE.format(0), encoding="utf-8")
    # This test runs inside the actual Stop-gate pytest subprocess.
    (baseline / "tests/smoke_test.py").write_text(
        "import os\nfrom src.candidate import Candidate\n\n"
        "def test_candidate():\n    assert Candidate.value in (1, 2)\n"
        f"    assert {KEY_NAME!r} not in os.environ\n"
        f"    assert {SECOND_KEY_NAME!r} not in os.environ\n"
        "    assert 'AVGRS_TEST_SECOND_KEY_ALIAS' not in os.environ\n", encoding="utf-8",
    )
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Fixture", "-c",
                 "user.email=test@local", "commit", "-qm", "baseline"]):
        subprocess.run(["git", *args], cwd=baseline, capture_output=True, check=True)
    queue = root / "state" / "queue"
    queue.mkdir(parents=True)
    (queue / ".daemon_heartbeat").touch()
    return root


@pytest.mark.parametrize(("openrouter", "mixed"), [(False, False), (True, False), (True, True)])
def test_cli_batch_with_repair_and_commit_bound_verification(workspace, openrouter, mixed, monkeypatch, capsys):
    requests = []
    errors = []
    base_url = api_workflow.OPENROUTER_BASE_URL if openrouter else "http://127.0.0.1/v1"
    config_path = workspace / "tools" / "config.yaml"
    custom_url = "http://127.0.0.1/v1"
    mixed_routes = {
        "researcher": (custom_url, SECOND_KEY, "medium"), "worker": (base_url, KEY, "low"),
        "verifier": (base_url, KEY, "high"), "synthesizer": (custom_url, SECOND_KEY, "minimal"),
    }
    config = "reasoning_effort:\n  pro: medium\n  flash: low\n"
    if mixed:
        config = "".join((
            "api_models:\n", *(f"  {role}: {role}\n" for role in mixed_routes),
            "api_base_urls:\n", *(f"  {role}: {url}\n" for role, (url, _, _) in mixed_routes.items()),
            "api_key_envs:\n", *(f"  {role}: {SECOND_KEY_NAME if url == custom_url else KEY_NAME}\n"
                                for role, (url, _, _) in mixed_routes.items()),
            "reasoning_effort:\n", *(f"  {role}: {effort}\n" for role, (_, _, effort) in mixed_routes.items()),
        ))
    config_path.write_text(config, encoding="utf-8")

    first_reply_sent = False
    second_started = asyncio.Event()

    async def handle(request):
        nonlocal first_reply_sent
        try:
            payload = json.loads(request.content)
            url, key, effort = mixed_routes[payload["model"]] if mixed else (base_url, KEY, None)
            assert request.url == url + "/chat/completions"
            assert request.headers["Authorization"] == f"Bearer {key}"
            if mixed:
                if url == api_workflow.OPENROUTER_BASE_URL:
                    assert payload["reasoning"] == {"effort": effort} and "reasoning_effort" not in payload
                else:
                    assert payload["reasoning_effort"] == effort and "reasoning" not in payload
                    assert "session_id" not in payload and "provider" not in payload
            assert SECOND_KEY.encode() not in request.content
            messages = payload["messages"]
            assignment = next((message["content"] for message in messages
                               if (message.get("content") or "").startswith("Assigned slot: ")), None)
            if assignment:
                slot = json.loads(assignment.splitlines()[0].removeprefix("Assigned slot: "))
                if slot["slot_index"] == 1:
                    if any(message["role"] == "tool" for message in messages):
                        await asyncio.wait_for(second_started.wait(), 5)
                    else:
                        await asyncio.sleep(0)
                        assert not second_started.is_set()
                        first_reply_sent = True
                else:
                    assert first_reply_sent
                    second_started.set()
            requests.append(payload)
            reply = provider_reply(payload, openrouter)
            return httpx.Response(200, json={"choices": [reply], "model": payload["model"],
                                             "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
        except (AssertionError, AttributeError, KeyError, TypeError, ValueError) as exc:
            errors.append(repr(exc))
            raise

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setenv(KEY_NAME, KEY)
    if mixed:
        monkeypatch.setenv(SECOND_KEY_NAME, SECOND_KEY)
        monkeypatch.setenv("AVGRS_TEST_SECOND_KEY_ALIAS", SECOND_KEY)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(workspace))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    state = workspace / "state"
    pending = state / "queue" / "pending"
    first_ticket = pending / "exp_0001.json"
    artifacts = state / "artifacts" / "experiments"
    batch_finished = Event()

    def simulate_result():
        while not first_ticket.exists():
            if batch_finished.wait(.05):
                return
        (artifacts / "exp_0001/telemetry.json").write_text('{"status":"COMPLETED"}', encoding="utf-8")
        subprocess.run([sys.executable, str(workspace / "tools/db_cli.py"), "finalize", "--exp-id",
                        "exp_0001", "--status", "COMPLETED"], cwd=workspace, capture_output=True,
                       env={k: v for k, v in os.environ.items() if k != KEY_NAME}, check=True, timeout=30)

    with ThreadPoolExecutor(max_workers=1) as pool:
        daemon = pool.submit(simulate_result)
        try:
            overrides = [] if mixed else ["--model", "mock/learner", "--base-url", base_url, "--api-key-env", KEY_NAME]
            status = api_workflow.main([
                "--workspace", str(workspace), "--goal", "Exercise both branches", *overrides,
                "--batch-size", "2", "--require-daemon", "--poll-sec", ".05", "--poll-timeout-sec", "20",
            ])
        finally:
            batch_finished.set()
        daemon.result()

    out, err = capsys.readouterr()
    assert not errors, errors
    assert KEY not in out + err and SECOND_KEY not in out + err
    assert status == 0, err
    summary = json.loads(out)
    assert summary["experiments"] == {"exp_0001": "COMPLETED", "exp_0002": "FAILED"}, summary["issues"]
    assert set(summary["issues"]) == {"exp_0002"} and not summary["deferred"]
    assert summary["usage"]["prompt_tokens"] == len(requests) * 10
    assert summary["usage"]["completion_tokens"] == len(requests) * 5
    efforts = []
    for request in requests:
        uses_openrouter = mixed_routes[request["model"]][0] == api_workflow.OPENROUTER_BASE_URL if mixed else openrouter
        if uses_openrouter:
            assert "reasoning_effort" not in request
            efforts.append(request["reasoning"]["effort"])
        else:
            assert "reasoning" not in request
            efforts.append(request["reasoning_effort"])
    probe_count = 6
    assert efforts[:probe_count] == (["medium", "medium", "medium", "low", "high", "minimal"]
                                     if mixed else ["medium", "medium", "medium", "low", "medium", "medium"])
    researcher_tool_names = [
        "search_experiments",
        "get_literature_context",
        "search_external_literature",
        "fetch_html_pages", "read_tool_page",
    ]
    for idx in range(3):
        assert [tool["function"]["name"] for tool in requests[idx]["tools"]] == researcher_tool_names
        assert requests[idx]["response_format"]["type"] == "json_schema"
    assert requests[2]["tool_choice"] == "none"
    assert [tool["function"]["name"] for tool in requests[3]["tools"]] == ["fetch_html_pages", "read_tool_page"]
    assert requests[3]["response_format"]["type"] == "json_schema"
    assert requests[3]["tool_choice"] == "none"
    assert [tool["function"]["name"] for tool in requests[4]["tools"]] == ["read_review_source", "read_tool_page"]
    assert requests[4]["tool_choice"] == "none"
    assert requests[4]["response_format"]["type"] == "json_schema"
    assert "tools" not in requests[5]
    proposals = []
    initial_worker_prefixes = {}
    verifier_requests = {}
    synthesis_prefixes = []
    worker_requests = {}
    for request, effort in zip(requests[probe_count:], efforts[probe_count:]):
        tools = {tool["function"]["name"] for tool in request.get("tools", [])}
        schema = request.get("response_format", {}).get("json_schema", {}).get("schema", {})
        properties = schema.get("properties", {})
        worker = "files" in properties
        researcher = "hypothesis_markdown" in properties
        system = request["messages"][0]["content"]
        for name in [*researcher_tool_names, "read_review_source"]:
            assert (name in system) == (name in tools)
        for message in request["messages"]:
            if message["role"] in {"system", "user"}:
                assert not re.search(r"\bfinish\b|python3 tools/|run_command", message["content"])
        assert (tools == {"fetch_html_pages", "read_tool_page"}) == worker
        assert (tools == set(researcher_tool_names)) == researcher
        if mixed:
            role = ("worker" if worker else "verifier" if "approved" in properties else
                    "synthesizer" if "writeup_markdown" in properties else "researcher")
            assert request["model"] == role
        else:
            assert effort == ("low" if worker else "medium")
        if researcher and any(message["role"] == "tool" for message in request["messages"]):
            proposals.append(request["messages"])
        if "approved" in properties:
            transcript = "\n".join(message.get("content") or "" for message in request["messages"])
            exp_id = "exp_0001" if "exp_0001" in transcript else "exp_0002"
            verifier_requests.setdefault(exp_id, []).append(request)
        if "writeup_markdown" in properties:
            prefix, assignment, goal, snapshots = request["messages"][1]["content"].split("\n\n", 3)
            assert "HYPOTHESIS.md, candidate.diff, telemetry.json, and error.log" in prefix
            assert assignment.startswith("Experiment ") and "Artifact directory:" in assignment
            assert "Research goal: Exercise both branches" in goal
            assert snapshots.startswith("Local file snapshots:")
            synthesis_prefixes.append(prefix)
        if worker:
            transcript = "\n".join(message.get("content") or "" for message in request["messages"])
            exp_id = re.search(r"\[AVGRS_EXP_ID: (exp_\d+)\]", transcript)[1]
            worker_requests.setdefault(exp_id, []).append(request)
        if worker and len(request["messages"]) == 2:
            instructions, assignment = request["messages"]
            assert instructions["role"] == "system" and assignment["role"] == "user"
            prompt = assignment["content"]
            assert "Research goal: Exercise both branches" in prompt
            snapshots, paths, hypothesis = prompt.split("\n\n", 2)
            assert list(json.loads(snapshots.split("\n", 1)[1])) == [
                "src/interface.py", "tests/smoke_test.py", "src/candidate.py",
            ]
            assert paths.startswith("Assigned worktree: ")
            assert paths.splitlines()[1].startswith("Hypothesis path: ")
            exp_id = re.fullmatch(r"\[AVGRS_EXP_ID: (exp_\d+)\]", paths.splitlines()[2])[1]
            assert hypothesis.rsplit("\n\n", 1)[-1].startswith('Hypothesis snapshot:\n{"HYPOTHESIS.md": ')
            initial_worker_prefixes.setdefault(exp_id, (instructions, snapshots))
    assert set(initial_worker_prefixes) == {"exp_0001", "exp_0002"}
    assert initial_worker_prefixes["exp_0001"] == initial_worker_prefixes["exp_0002"]
    assert len(verifier_requests) == len(synthesis_prefixes) == 2
    for exp_id, entries in verifier_requests.items():
        prompt = entries[0]["messages"][1]["content"]
        assert "Research goal: Exercise both branches" in prompt
        assert "Baseline file snapshots:" not in prompt
        assert "The patch compares the workspace baseline" in prompt
        snapshots = json.loads(prompt.split("Local file snapshots:\n", 1)[1])
        assert snapshots["src/candidate.py"] == CANDIDATE.format(1 if exp_id == "exp_0001" else 2)
        assert snapshots["src/interface.py"] == "class BaseLearner:\n    pass\n"
    assert synthesis_prefixes[0] == synthesis_prefixes[1]
    if not openrouter:
        # exp_0002 goes through 3 verification iterations and reuses both verifier and worker conversations.
        exp2_ver = verifier_requests["exp_0002"]
        assert len(exp2_ver) == 3
        assert [len(req["messages"]) for req in exp2_ver] == [2, 4, 6]
        assert exp2_ver[1]["messages"][:2] == exp2_ver[0]["messages"]
        assert exp2_ver[2]["messages"][:4] == exp2_ver[1]["messages"]
        assert "HYPOTHESIS.md" in exp2_ver[0]["messages"][1]["content"]
        assert "baseline/interface.py" not in exp2_ver[0]["messages"][1]["content"]
        assert "HYPOTHESIS.md" not in exp2_ver[1]["messages"][-1]["content"]
        assert '"src/interface.py"' in exp2_ver[1]["messages"][-1]["content"]
        assert "Revised diff snapshot:" in exp2_ver[1]["messages"][-1]["content"]
        exp2_wrk = worker_requests["exp_0002"]
        assert len(exp2_wrk) == 3
        assert [len(req["messages"]) for req in exp2_wrk] == [2, 4, 6]
        assert exp2_wrk[1]["messages"][:2] == exp2_wrk[0]["messages"]
        assert "Assigned worktree snapshots:" not in exp2_wrk[1]["messages"][-1]["content"]
        assert "Hypothesis snapshot:" not in exp2_wrk[1]["messages"][-1]["content"]
        assert "Verifier feedback:" in exp2_wrk[1]["messages"][-1]["content"]
    ticket = json.loads(first_ticket.read_text())
    approved = json.loads((artifacts / "exp_0001/verification.json").read_text())
    assert approved["approved"] is True and ticket["commit_hash"] == approved["commit_hash"]
    assert not (pending / "exp_0002.json").exists()
    rejected = json.loads((artifacts / "exp_0002/verification.json").read_text())
    assert rejected["approved"] is False
    assert rejected["iteration"] == (3 if not openrouter else 1)
    for exp_id in summary["experiments"]:
        assert (artifacts / exp_id / "writeup.md").read_text().strip() == "# Observations"
        assert not (workspace / "worktrees" / exp_id).exists()
    assert any("SyntaxError" in str(request["messages"]) and "broken =" in str(request["messages"])
               for request in requests)
    assert any(message["role"] == "tool" and "replay" in message["content"]
               for request in requests for message in request["messages"])
    first_proposal, second_proposal = proposals
    assert first_proposal[:2] == second_proposal[:2]
    system, shared, first_slot, tool_call, tool_result = first_proposal
    assert system["role"] == "system" and shared["role"] == "user"
    assert shared["content"].startswith("Baseline file snapshots:\n")
    assert "Research goal: Exercise both branches" in shared["content"]
    assert "class BaseLearner" in shared["content"] and "class Candidate" in shared["content"]
    assert "Assigned slot:" not in shared["content"] and "parent_diffs" not in shared["content"]
    assert "Assigned slot:" in first_slot["content"] and "parent_diffs" in first_slot["content"]
    assert first_slot != second_proposal[2]
    assert tool_call["role"] == "assistant" and tool_call["tool_calls"][0]["function"]["name"] == "search_experiments"
    assert tool_result["role"] == "tool" and "replay" in tool_result["content"]
    snapshot, = (state / "runs").glob("*.json")
    dashboard = json.loads(snapshot.read_text())
    assert dashboard["harness"] == "api" and dashboard["mode"] == "pipelined" and dashboard["state"] == "finished"


def test_model_defaults_and_custom_endpoint_credentials(monkeypatch):
    monkeypatch.setattr(api_workflow, "load_config", lambda root: {})
    monkeypatch.setenv("OPENROUTER_MODEL", "fixture/default")
    options = api_workflow.parse_args(["--check-models", "--flash-model", "fixture/worker"])
    assert (options.api_key_env, options.pro_model, options.flash_model) == (
        "OPENROUTER_API_KEY", "fixture/default", "fixture/worker",
    )
    assert options.pro_effort is None and options.flash_effort is None
    with pytest.raises(SystemExit):
        api_workflow.parse_args(["--check-models", "--base-url", "https://example.com/v1", "--model", "fixture/model"])


def test_synthesis_only_resolves_its_own_route(monkeypatch):
    config = {
        "api_models": {"synthesizer": "fixture/synth"},
        "api_base_urls": {"researcher": "https://research.example/v1", "synthesizer": "https://synth.example/v1/"},
        "api_key_envs": {"synthesizer": SECOND_KEY_NAME},
        "reasoning_effort": {"synthesizer": "low"},
    }
    monkeypatch.setattr(api_workflow, "load_config", lambda root: config)
    options = api_workflow.parse_args(["--synthesis-only"])
    assert options.role_routes == {"synthesizer": ("https://synth.example/v1", SECOND_KEY_NAME)}
    assert options.role_models["synthesizer"] == "fixture/synth"
    assert options.role_efforts["synthesizer"] == "low"


def test_provider_preflight_failure_prevents_experiments(workspace, monkeypatch, capsys):
    client_type = httpx.AsyncClient
    requests = []

    def deny(request):
        requests.append(request.url.path)
        return httpx.Response(401, text=f"Rejected {KEY}")

    (workspace / "tools" / "config.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(deny), **kwargs))
    status = api_workflow.main(["--workspace", str(workspace), "--goal", "Fail preflight", "--model", "fixture/model"])
    out, err = capsys.readouterr()
    assert status == 1 and requests == ["/api/v1/chat/completions"]
    assert not out and "HTTP 401" in err and KEY not in err
    db = sqlite3.connect(workspace / "state/state.db")
    try:
        assert db.execute("SELECT COUNT(*) FROM experiments").fetchone() == (0,)
    finally:
        db.close()


def test_verifier_only_preflight_failure_aborts_before_starting(workspace, monkeypatch, capsys):
    client_type = httpx.AsyncClient
    probed_models = []

    def handle(request):
        payload = json.loads(request.content)
        probed_models.append(payload["model"])
        if payload["model"] == "bad/verifier":
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        reply = provider_reply(payload, False)
        return httpx.Response(200, json={"choices": [reply], "model": payload["model"],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    (workspace / "tools" / "config.yaml").write_text(
        "api_models:\n"
        "  researcher: ok/researcher\n"
        "  worker: ok/worker\n"
        "  verifier: bad/verifier\n"
        "  synthesizer: ok/synthesizer\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs))
    status = api_workflow.main(["--workspace", str(workspace), "--goal", "Fail verifier preflight"])
    out, err = capsys.readouterr()
    assert status == 1
    assert not out
    assert "Verifier capability check failed (bad/verifier)" in err
    assert "HTTP 400" in err
    assert probed_models == ["ok/researcher", "ok/researcher", "ok/researcher", "ok/worker", "bad/verifier"]
    db = sqlite3.connect(workspace / "state/state.db")
    try:
        assert db.execute("SELECT COUNT(*) FROM experiments").fetchone() == (0,)
    finally:
        db.close()


def test_openrouter_verification_loop_reuses_session_id_across_rounds(workspace, monkeypatch, capsys):
    client_type = httpx.AsyncClient
    requests = []

    def handle(request):
        payload = json.loads(request.content)
        requests.append(payload)
        reply = provider_reply(payload, False)
        return httpx.Response(200, json={"choices": [reply], "model": payload["model"],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    (workspace / "tools" / "config.yaml").write_text(
        "api_models:\n"
        "  researcher: mock/learner\n"
        "  worker: mock/worker\n"
        "  verifier: mock/verifier\n"
        "  synthesizer: mock/learner\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setenv("AVGRS_WORKSPACE", str(workspace))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs))

    state = workspace / "state"
    pending = state / "queue" / "pending"
    first_ticket = pending / "exp_0001.json"
    artifacts = state / "artifacts" / "experiments"
    batch_finished = Event()

    def simulate_result():
        while not first_ticket.exists():
            if batch_finished.wait(.05):
                return
        (artifacts / "exp_0001/telemetry.json").write_text('{"status":"COMPLETED"}', encoding="utf-8")
        subprocess.run([sys.executable, str(workspace / "tools/db_cli.py"), "finalize", "--exp-id",
                        "exp_0001", "--status", "COMPLETED"], cwd=workspace, capture_output=True,
                       env={k: v for k, v in os.environ.items() if k != "OPENROUTER_API_KEY"}, check=True, timeout=30)

    with ThreadPoolExecutor(max_workers=1) as pool:
        daemon = pool.submit(simulate_result)
        try:
            status = api_workflow.main([
                "--workspace", str(workspace), "--goal", "Verify session reuse",
                "--batch-size", "2", "--require-daemon",
                "--poll-sec", ".05", "--poll-timeout-sec", "20",
            ])
        finally:
            batch_finished.set()
        daemon.result()

    out, err = capsys.readouterr()
    assert status == 0, err
    exp2_verifier = [
        req for req in requests
        if req["model"] == "mock/verifier"
        and "approved" in req.get("response_format", {}).get("json_schema", {}).get("schema", {}).get("properties", {})
        and "exp_0002" in "\n".join(m.get("content") or "" for m in req["messages"])
    ]
    assert len(exp2_verifier) == 3
    assert len({req["session_id"] for req in exp2_verifier}) == 1
    assert [len(req["messages"]) for req in exp2_verifier] == [2, 4, 6]
    assert exp2_verifier[1]["messages"][:2] == exp2_verifier[0]["messages"]
    assert exp2_verifier[2]["messages"][:4] == exp2_verifier[1]["messages"]
    assert "HYPOTHESIS.md" in exp2_verifier[0]["messages"][1]["content"]
    assert "baseline/interface.py" not in exp2_verifier[0]["messages"][1]["content"]
    assert "HYPOTHESIS.md" not in exp2_verifier[1]["messages"][-1]["content"]
    assert "baseline/interface.py" not in exp2_verifier[1]["messages"][-1]["content"]

    exp2_worker = [
        req for req in requests
        if req["model"] == "mock/worker"
        and "files" in req.get("response_format", {}).get("json_schema", {}).get("schema", {}).get("properties", {})
        and "exp_0002" in "\n".join(m.get("content") or "" for m in req["messages"])
    ]
    assert len(exp2_worker) == 3
    assert len({req["session_id"] for req in exp2_worker}) == 1
    assert [len(req["messages"]) for req in exp2_worker] == [2, 4, 6]
    assert "Assigned worktree snapshots:" not in exp2_worker[1]["messages"][-1]["content"]
    assert "Hypothesis snapshot:" not in exp2_worker[1]["messages"][-1]["content"]


def test_provider_order_shared_ignore_and_no_fallbacks_in_preflight(workspace, monkeypatch, capsys):
    client_type = httpx.AsyncClient
    captured = []

    def handle(request):
        payload = json.loads(request.content)
        captured.append((str(request.url), payload))
        reply = provider_reply(payload, False)
        return httpx.Response(200, json={"choices": [reply], "model": payload["model"],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    (workspace / "tools" / "config.yaml").write_text(
        "api_models:\n"
        "  researcher: ok/researcher\n"
        "  worker: ok/worker\n"
        "  verifier: ok/verifier\n"
        "  synthesizer: ok/synthesizer\n"
        "api_base_urls:\n"
        "  researcher: https://openrouter.ai/api/v1\n"
        "  worker: https://openrouter.ai/api/v1\n"
        "  verifier: https://openrouter.ai/api/v1\n"
        "  synthesizer: http://127.0.0.1/v1\n"
        "api_key_envs:\n"
        f"  researcher: {KEY_NAME}\n"
        f"  worker: {KEY_NAME}\n"
        f"  verifier: {KEY_NAME}\n"
        f"  synthesizer: {SECOND_KEY_NAME}\n"
        "api_provider_ignore:\n"
        "  - relace\n"
        "  - wafer\n"
        "api_provider_order:\n"
        "  researcher:\n"
        "    - azure\n"
        "    - google-vertex/global\n"
        "  worker:\n"
        "    - pareto-inference/fp8\n"
        "    - deepinfra/fp8/flex\n"
        "  verifier:\n"
        "    - google-ai-studio/flex\n"
        "    - azure\n"
        "  synthesizer:\n"
        "    - azure\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(KEY_NAME, KEY)
    monkeypatch.setenv(SECOND_KEY_NAME, SECOND_KEY)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs))
    status = api_workflow.main(["--workspace", str(workspace), "--check-models"])
    out, err = capsys.readouterr()
    assert status == 0, err
    assert json.loads(out)["status"] == "ready"
    by_model = {}
    for url, payload in captured:
        by_model.setdefault(payload["model"], []).append((url, payload))
    for _, payload in by_model["ok/researcher"]:
        assert payload["provider"] == {
            "require_parameters": True,
            "allow_fallbacks": False,
            "order": ["azure", "google-vertex/global"],
            "ignore": ["relace", "wafer"],
        }
    assert by_model["ok/worker"][0][1]["provider"] == {
        "require_parameters": True,
        "allow_fallbacks": False,
        "order": ["pareto-inference/fp8", "deepinfra/fp8/flex"],
        "ignore": ["relace", "wafer"],
    }
    assert by_model["ok/verifier"][0][1]["provider"] == {
        "require_parameters": True,
        "allow_fallbacks": False,
        "order": ["google-ai-studio/flex", "azure"],
        "ignore": ["relace", "wafer"],
    }
    assert "provider" not in by_model["ok/synthesizer"][0][1]


def test_provider_config_validation_and_default_workspace_config():
    # Overlapping order/ignore is rejected immediately during config resolution.
    bad_config = {
        "api_models": {"researcher": "m", "worker": "m", "verifier": "m", "synthesizer": "m"},
        "api_provider_ignore": ["relace"],
        "api_provider_order": {"worker": ["digitalocean", "relace"]},
    }
    routes = {role: (api_workflow.OPENROUTER_BASE_URL, "OPENROUTER_API_KEY") for role in api_workflow.ROLE_TIERS}
    with pytest.raises(ValueError, match="overlaps api_provider_ignore"):
        api_workflow.resolve_api_providers(bad_config, routes)

    options = api_workflow.parse_args(["--workspace", str(WORKSPACE), "--check-models"])
    gemini_url = "https://generativelanguage.googleapis.com/v1beta/openai"
    for role in ("researcher", "verifier", "synthesizer"):
        assert options.role_routes[role] == (gemini_url, "GEMINI_API_KEY")
        assert options.role_models[role] == "gemini-4-neon"
        assert options.role_providers[role] == ((), ())
    assert options.role_routes["worker"] == routes["worker"]
    assert options.role_models["worker"].startswith("deepseek/")
    assert options.role_providers["worker"][0]
    assert "relace" in options.role_providers["worker"][1]

    # The saved provider preferences apply when OpenRouter is selected for all roles.
    options = api_workflow.parse_args([
        "--workspace", str(WORKSPACE), "--check-models",
        "--base-url", api_workflow.OPENROUTER_BASE_URL,
    ])
    for role in api_workflow.ROLE_TIERS:
        order, ignore = options.role_providers[role]
        assert order, f"{role} must define an OpenRouter provider order"
        assert "relace" in ignore
        assert "wafer" in ignore
        assert not (set(order) & set(ignore))
    assert "pareto-inference/fp8" in options.role_providers["worker"][0]
    assert "deepinfra/fp8/flex" in options.role_providers["worker"][0]
    assert "google-vertex/global" in options.role_providers["worker"][0]
    assert "azure" in options.role_providers["researcher"][0]
    assert "google-vertex/global" in options.role_providers["researcher"][0]
    assert "amazon-bedrock/global" in options.role_providers["researcher"][0]
    assert options.request_timeout_sec == 300.0


def test_api_request_timeout_sec_config_and_cli_override(workspace):
    config_path = workspace / "tools" / "config.yaml"
    base_cfg = (
        "api_models:\n"
        "  researcher: ok/researcher\n"
        "  worker: ok/worker\n"
        "  verifier: ok/verifier\n"
        "  synthesizer: ok/synthesizer\n"
    )
    # Missing from config -> falls back to 300.0
    config_path.write_text(base_cfg, encoding="utf-8")
    opts = api_workflow.parse_args(["--workspace", str(workspace), "--check-models"])
    assert opts.request_timeout_sec == 300.0

    # Configured value is respected
    config_path.write_text(base_cfg + "api_request_timeout_sec: 450\n", encoding="utf-8")
    opts = api_workflow.parse_args(["--workspace", str(workspace), "--check-models"])
    assert opts.request_timeout_sec == 450.0

    # CLI flag overrides config value
    opts = api_workflow.parse_args([
        "--workspace", str(workspace), "--check-models", "--request-timeout-sec", "180.5",
    ])
    assert opts.request_timeout_sec == 180.5

    # Invalid config values are rejected
    for bad in ("0", "-10", "true", '"fast"'):
        config_path.write_text(base_cfg + f"api_request_timeout_sec: {bad}\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            api_workflow.parse_args(["--workspace", str(workspace), "--check-models"])
