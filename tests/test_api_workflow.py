"""Run the API-key launcher against a simulated provider and a simulated GPU result."""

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


def provider_reply(payload, mode):
    messages = payload["messages"]
    transcript = "\n".join(message.get("content") or "" for message in messages)
    assert KEY not in transcript
    tool_names = {tool["function"]["name"] for tool in payload.get("tools", [])}
    if "search_experiments" in tool_names:
        query = "AVGRS_PROBE" if "AVGRS_PROBE" in transcript else "replay"
        if any(message["role"] == "tool" for message in messages):
            return model_choice("Search complete.")
        return model_choice(None, calls=[{
            "id": "lookup-1", "type": "function",
            "function": {"name": "search_experiments", "arguments": json.dumps({"query": query})},
        }])

    fields = payload["response_format"]["json_schema"]["schema"]["properties"]
    if "ok" in fields:
        answer = {"ok": True}
    elif "hypothesis_markdown" in fields:
        slot = json.loads(re.search(r"^Assigned slot: (.+)$", transcript, re.MULTILINE)[1])
        title = "Memory replay" if slot["slot_index"] == 1 else "Gradient projection"
        answer = {
            "title": title, "hypothesis": title, "hypothesis_markdown": "# " + title,
            "rationale": "Test the assigned direction", "parent_exp_id": slot["primary_exp_id"],
            "secondary_parent_exp_id": slot["secondary_exp_id"], "relation": slot["relation"],
            "lit_ids": [], "new_literature": [], "mechanism_tags": [],
        }
    elif "files" in fields:
        assert tool_names == {"fetch_html_pages"}
        ids = set(re.findall(r"\[AVGRS_EXP_ID: (exp_\d+)\]", transcript))
        assert len(ids) == 1, "worker conversations must be isolated"
        first = ids == {"exp_0001"}
        previous = any(message["role"] == "assistant" for message in messages)
        # Make the first worker fail the AST gate once and repair on its second turn.
        source = "broken =\n" if first and not previous else CANDIDATE.format(1 if first else 2)
        answer = {"summary": "Candidate edit", "files": [{"path": "src/candidate.py", "content": source}]}
    elif "approved" in fields:
        assert "+    value = " in transcript
        first = "exp_0001" in transcript
        decision = True if first else (False if mode == "staged" else "true")
        answer = {"approved": decision, "reason": "Fixture verifier decision"}
    else:
        assert "writeup_markdown" in fields
        answer = {"writeup_markdown": "# Observations", "literature": []}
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


@pytest.mark.parametrize(("mode", "mixed"), [("staged", False), ("pipelined", False), ("pipelined", True)])
def test_cli_batch_with_repair_and_commit_bound_verification(workspace, mode, mixed, monkeypatch, capsys):
    requests = []
    errors = []
    openrouter = mode == "pipelined"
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

    def handle(request):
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
            requests.append(payload)
            reply = provider_reply(payload, mode)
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
                "--workspace", str(workspace), "--goal", "Exercise both branches", "--mode", mode, *overrides,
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
    probe_count = 6 if mixed else 4
    assert efforts[:probe_count] == (["medium", "medium", "medium", "low", "high", "minimal"]
                                     if mixed else ["medium", "medium", "medium", "low"])
    assert requests[3]["tools"][0]["function"]["name"] == "fetch_html_pages"
    assert requests[3]["response_format"]["type"] == "json_schema"
    proposals = []
    initial_worker_prefixes = {}
    for request, effort in zip(requests[probe_count:], efforts[probe_count:]):
        tools = {tool["function"]["name"] for tool in request.get("tools", [])}
        schema = request.get("response_format", {}).get("json_schema", {}).get("schema", {})
        properties = schema.get("properties", {})
        worker = "files" in properties
        assert (tools == {"fetch_html_pages"}) == worker
        if mixed:
            role = ("worker" if worker else "verifier" if "approved" in properties else
                    "synthesizer" if "writeup_markdown" in properties else "researcher")
            assert request["model"] == role
        else:
            assert effort == ("low" if worker else "medium")
        if "hypothesis_markdown" in properties:
            proposals.append(request["messages"])
        if "files" in properties and len(request["messages"]) == 2:
            instructions, assignment = request["messages"]
            assert instructions["role"] == "system" and assignment["role"] == "user"
            prompt = assignment["content"]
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
    ticket = json.loads(first_ticket.read_text())
    approved = json.loads((artifacts / "exp_0001/verification.json").read_text())
    assert approved["approved"] is True and ticket["commit_hash"] == approved["commit_hash"]
    assert not (pending / "exp_0002.json").exists()
    rejected = json.loads((artifacts / "exp_0002/verification.json").read_text())
    assert rejected["approved"] is False
    assert rejected["iteration"] == (3 if mode == "staged" else 1)
    for exp_id in summary["experiments"]:
        assert (artifacts / exp_id / "writeup.md").read_text().strip() == "# Observations"
        assert not (workspace / "worktrees" / exp_id).exists()
    assert any("SyntaxError" in str(request["messages"]) and "broken =" in str(request["messages"])
               for request in requests)
    assert any(message["role"] == "tool" and "replay" in message["content"]
               for request in requests for message in request["messages"])
    first_proposal, second_proposal = proposals
    assert first_proposal[:2] == second_proposal[:2]
    system, shared, first_slot, evidence = first_proposal
    assert system["role"] == "system" and shared["role"] == "user"
    assert shared["content"].startswith("Baseline file snapshots:\n")
    assert "Research goal: Exercise both branches" in shared["content"]
    assert "class BaseLearner" in shared["content"] and "class Candidate" in shared["content"]
    assert "Assigned slot:" not in shared["content"] and "parent_diffs" not in shared["content"]
    assert "Assigned slot:" in first_slot["content"] and "parent_diffs" in first_slot["content"]
    assert first_slot != second_proposal[2]
    assert "Local search results" in evidence["content"]
    snapshot, = (state / "runs").glob("*.json")
    dashboard = json.loads(snapshot.read_text())
    assert dashboard["harness"] == "api" and dashboard["mode"] == mode and dashboard["state"] == "finished"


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
