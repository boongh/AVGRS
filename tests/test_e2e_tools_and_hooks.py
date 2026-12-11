"""E2E Tier 1/2/3 tests for avgrs_workspace/tools/:
db_cli.py, worktree_cli.py, pre_tool_guard.py, stop_hook.py, submit_benchmark.py, report.py.

All tests operate strictly on tmp_path-isolated copies via `isolated_avgrs_workspace`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from conftest import AVGRS_WORKSPACE, HIDDEN_BENCHMARK, IsolatedWorkspace

ALLOWED_XML_NS = {
    "http://www.w3.org/2000/svg",
    "http://www.w3.org/1999/xlink",
    "http://www.w3.org/1999/xhtml",
    "http://www.w3.org/XML/1998/namespace",
}

_FORBIDDEN_JS_API_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fetch", re.compile(r"\bfetch\b")),
    ("XMLHttpRequest", re.compile(r"\bXMLHttpRequest\b")),
    ("WebSocket", re.compile(r"\bWebSocket\b")),
    ("EventSource", re.compile(r"\bEventSource\b")),
    ("navigator.sendBeacon", re.compile(r"\bnavigator\s*\.\s*sendBeacon\b")),
)

_NS_CALL_RE = re.compile(
    r"""(?:createElementNS|setAttributeNS)\(\s*(['"`])([^'"`]+)\1""",
    flags=re.IGNORECASE,
)


def _strip_js_comments(js: str) -> str:
    """Remove JS // line comments and /* */ block comments outside string literals."""
    out: list[str] = []
    i = 0
    n = len(js)
    quote: str | None = None
    escape = False
    while i < n:
        ch = js[i]
        if quote is not None:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = None
            i += 1
            continue

        if ch in ('"', "'", "`"):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and js[i + 1] == "/":
            i += 2
            while i < n and js[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and js[i + 1] == "*":
            i += 2
            while i + 1 < n and not (js[i] == "*" and js[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_json_stdout(proc: subprocess.CompletedProcess[str], context: str) -> Any:
    assert proc.returncode == 0, (
        f"{context} failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    out = proc.stdout.strip()
    assert out, f"{context} produced empty stdout (expected JSON)"
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{context} did not emit valid JSON: {out!r}") from exc


def _hook_is_blocked(proc: subprocess.CompletedProcess[str]) -> bool:
    """Interpret standard Antigravity / Claude PreToolUse & Stop hook responses."""
    out = proc.stdout.strip()
    if out:
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            decision = str(payload.get("decision", "")).lower()
            if decision in {"block", "deny", "reject"}:
                return True
            if decision in {"allow", "approve", "pass"}:
                return False
            if payload.get("continue") is False:
                return True
            hook_out = payload.get("hookSpecificOutput")
            if isinstance(hook_out, dict):
                perm = str(hook_out.get("permissionDecision", "")).lower()
                if perm in {"deny", "block"}:
                    return True
                if perm == "allow":
                    return False
            if "allowed" in payload and isinstance(payload["allowed"], bool):
                return not payload["allowed"]
    return proc.returncode != 0


def _hook_payload(
    *,
    tool_name: str,
    path: Path | str,
    session_id: str,
    agent_name: str = "avgrs-worker",
    workspace_root: Path,
) -> str:
    path_str = str(path)
    return json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": {
                "path": path_str,
                "Path": path_str,
                "file_path": path_str,
                "target_file": path_str,
                "TargetFile": path_str,
            },
            "session_id": session_id,
            "agent_name": agent_name,
            "role": agent_name,
            "cwd": str(workspace_root),
        }
    )


def _stop_payload(
    *,
    session_id: str,
    agent_name: str,
    workspace_root: Path,
    exp_id: str | None = None,
) -> str:
    data: dict[str, Any] = {
        "hook_event_name": "Stop",
        "session_id": session_id,
        "agent_name": agent_name,
        "role": agent_name,
        "cwd": str(workspace_root),
    }
    if exp_id is not None:
        data["exp_id"] = exp_id
    return json.dumps(data)


class _ReportHTMLInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.external_urls: list[str] = []
        self.in_style = False
        self.in_script = False
        self.styles: list[str] = []
        self.scripts: list[str] = []
        self._buf: list[str] = []
        self.title_seen = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self.title_seen = True
        elif t == "style":
            self.in_style = True
            self._buf = []
        elif t == "script":
            self.in_script = True
            self._buf = []

        for attr_name, attr_val in attrs:
            if attr_val is None:
                continue
            an = attr_name.lower()
            val = attr_val.strip()
            if an == "xmlns" or an.startswith("xmlns:"):
                if val.startswith(("http://", "https://")) and val not in ALLOWED_XML_NS:
                    self.external_urls.append(f"{t}[{an}]={val}")
                continue
            if an in {"src", "href", "xlink:href", "srcset", "poster", "data", "action"} and (
                val.startswith(("http://", "https://", "//"))
            ):
                self.external_urls.append(f"{t}[{an}]={val}")
            if an == "style":
                self.styles.append(val)
                if "http://" in val or "https://" in val or "@import" in val.lower():
                    self.external_urls.append(f"{t}[style]={val}")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "style" and self.in_style:
            self.in_style = False
            self.styles.append("".join(self._buf))
            self._buf = []
        elif t == "script" and self.in_script:
            self.in_script = False
            self.scripts.append("".join(self._buf))
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self.in_style or self.in_script:
            self._buf.append(data)

    def close(self) -> None:
        super().close()
        if self.in_style and self._buf:
            self.styles.append("".join(self._buf))
            self._buf = []
            self.in_style = False
        if self.in_script and self._buf:
            self.scripts.append("".join(self._buf))
            self._buf = []
            self.in_script = False


def test_db_cli_schema_propose_lit_fts5_context_finalize(
    isolated_avgrs_workspace: IsolatedWorkspace,
) -> None:
    ws = isolated_avgrs_workspace
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]

    init_res = _parse_json_stdout(
        ws.run_tool("db_cli.py", [*db_prefix, "init"]),
        "db_cli init",
    )
    assert init_res is not None
    assert ws.db_path.is_file(), "state.db was not created by db_cli init"

    # Verify schema tables & FTS5 virtual tables
    with sqlite3.connect(ws.db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        expected_tables = {
            "experiments",
            "edges",
            "literature",
            "experiment_literature",
            "experiments_fts",
            "literature_fts",
        }
        assert expected_tables.issubset(tables), (
            f"Missing required DB tables: {expected_tables - tables}"
        )

        exp_cols = {row[1] for row in conn.execute("PRAGMA table_info(experiments)").fetchall()}
        assert {
            "exp_id",
            "title",
            "hypothesis",
            "status",
            "worker_attempts",
            "worker_session_id",
            "tier_reached",
            "primary_score",
            "wall_clock_sec",
            "peak_vram_mb",
            "commit_hash",
            "hypothesis_path",
            "diff_path",
            "telemetry_path",
            "error_log_path",
            "created_at",
            "updated_at",
        }.issubset(exp_cols)

    # Register literature (baseline + known dead end)
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "add-lit",
                "--lit-id",
                "lit_ewc",
                "--title",
                "Elastic Weight Consolidation Baseline",
                "--category",
                "KNOWN_BASELINE",
                "--summary",
                "Diagonal Fisher penalty protects task weights against catastrophic forgetting.",
                "--source-ref",
                "Kirkpatrick et al. 2017",
            ],
        ),
        "db_cli add-lit baseline",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "add-lit",
                "--lit-id",
                "lit_dead",
                "--title",
                "Unbounded Replay Buffer Collapse",
                "--category",
                "KNOWN_DEAD_END",
                "--summary",
                "Storing raw full-batch gradients causes OOM on 8GB VRAM cards.",
            ],
        ),
        "db_cli add-lit dead-end",
    )

    # Propose 3-node lineage: exp_001 -> exp_002 (EXTENDS) -> exp_003 (PIVOTS_FROM)
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_001",
                "--title",
                "Diagonal Fisher EWC",
                "--hypothesis",
                "Apply diagonal Fisher information penalty with lambda=400.",
                "--lit-ids",
                "lit_ewc",
            ],
        ),
        "db_cli propose exp_001",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_002",
                "--title",
                "Online EWC with EMA Fisher",
                "--hypothesis",
                "Use exponential moving average Fisher matrix across continual tasks.",
                "--parent",
                "exp_001",
                "--relation",
                "EXTENDS",
                "--rationale",
                "Reduces memory growth across tasks.",
            ],
        ),
        "db_cli propose exp_002",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_003",
                "--title",
                "Dark Experience Replay Hybrid",
                "--hypothesis",
                "Pivot from pure Fisher penalty to reservoir logits distillation.",
                "--parent",
                "exp_002",
                "--relation",
                "PIVOTS_FROM",
                "--rationale",
                "Improves class-incremental boundary separation.",
                "--lit-ids",
                "lit_dead",
            ],
        ),
        "db_cli propose exp_003",
    )

    # FTS5 full-text search
    search_exp = _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [*db_prefix, "search", "--query", "reservoir", "--scope", "all"],
        ),
        "db_cli search reservoir",
    )
    assert "exp_003" in json.dumps(search_exp), f"FTS5 search missed exp_003: {search_exp}"

    search_lit = _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [*db_prefix, "search", "--query", "Kirkpatrick", "--scope", "literature"],
        ),
        "db_cli search literature",
    )
    # Match on title/summary keyword "Fisher" as well if source_ref isn't in FTS
    if "lit_ewc" not in json.dumps(search_lit):
        search_lit = _parse_json_stdout(
            ws.run_tool(
                "db_cli.py",
                [*db_prefix, "search", "--query", "Fisher", "--scope", "literature"],
            ),
            "db_cli search literature Fisher",
        )
    assert "lit_ewc" in json.dumps(search_lit), f"FTS5 literature search missed lit_ewc: {search_lit}"

    # 2-hop recursive CTE context query from exp_003 must reach exp_002 (1 hop) AND exp_001 (2 hops)
    ctx = _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [*db_prefix, "context", "--exp-id", "exp_003", "--hops", "2"],
        ),
        "db_cli context 2-hop",
    )
    ctx_dump = json.dumps(ctx)
    assert "exp_002" in ctx_dump, f"2-hop context missing 1-hop neighbor exp_002: {ctx}"
    assert "exp_001" in ctx_dump, f"2-hop context missing 2-hop ancestor exp_001: {ctx}"
    assert "lit_dead" in ctx_dump, f"2-hop context missing linked literature lit_dead: {ctx}"

    # Finalize exp_003
    telemetry_path = ws.state / "artifacts" / "experiments" / "exp_003" / "telemetry.json"
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "finalize",
                "--exp-id",
                "exp_003",
                "--status",
                "COMPLETED",
                "--tier-reached",
                "3",
                "--primary-score",
                "0.875",
                "--wall-clock-sec",
                "14.2",
                "--peak-vram-mb",
                "512.0",
                "--commit-hash",
                "deadbeef123",
                "--telemetry-path",
                str(telemetry_path),
            ],
        ),
        "db_cli finalize",
    )

    got = _parse_json_stdout(
        ws.run_tool("db_cli.py", [*db_prefix, "get", "--exp-id", "exp_003"]),
        "db_cli get exp_003",
    )
    got_dump = json.dumps(got)
    assert "COMPLETED" in got_dump
    assert "0.875" in got_dump
    assert "deadbeef123" in got_dump


def test_worktree_cleanup_across_mount_paths_preserves_other_experiments(
    isolated_avgrs_workspace: IsolatedWorkspace, tmp_path: Path
) -> None:
    ws = isolated_avgrs_workspace
    repo = ws.workspace
    foreign_ws = tmp_path / "container-mount"
    for exp_id in ("exp_finished", "exp_active", "exp_legacy"):
        _parse_json_stdout(
            ws.run_tool("worktree_cli.py", ["create", "--exp-id", exp_id]), "worktree_cli create"
        )
        checkout = ws.worktrees / exp_id
        registration = repo / ".git" / "worktrees" / exp_id
        if exp_id == "exp_legacy":
            subprocess.run(["git", "-C", str(repo), "worktree", "unlock", str(checkout)], check=True)
        (checkout / ".git").write_text(
            f"gitdir: {foreign_ws / 'workspace/.git/worktrees' / exp_id}\n", encoding="utf-8"
        )
        (registration / "gitdir").write_text(
            f"{foreign_ws / 'worktrees' / exp_id / '.git'}\n", encoding="utf-8"
        )

    cleaned = _parse_json_stdout(
        ws.run_tool("worktree_cli.py", ["cleanup", "--exp-id", "exp_finished"]), "worktree_cli cleanup"
    )
    assert cleaned["removed_worktree"] and cleaned["removed_branch"]
    assert not (ws.worktrees / "exp_finished").exists()
    assert not (repo / ".git/worktrees/exp_finished").exists()
    assert (repo / ".git/worktrees/exp_active").is_dir()
    assert (repo / ".git/worktrees/exp_legacy").is_dir()

    # Git maintenance from the host also sees the foreign backlink as missing.
    subprocess.run(["git", "-C", str(repo), "worktree", "prune"], check=True)
    assert (repo / ".git/worktrees/exp_active").is_dir()
    # Make the original mount visible again and verify that the worker's edits can be exported.
    foreign_ws.symlink_to(ws.root, target_is_directory=True)
    active = ws.worktrees / "exp_active"
    (active / "src/helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    exported = _parse_json_stdout(
        ws.run_tool("worktree_cli.py", ["export-diff", "--exp-id", "exp_active", "--commit"]),
        "worktree_cli export-diff",
    )
    assert exported["has_changes"]
    assert "src/helper.py" in Path(exported["diff_path"]).read_text(encoding="utf-8")


def test_worktree_cli_create_hypothesis_diff_and_cleanup(
    isolated_avgrs_workspace: IsolatedWorkspace,
) -> None:
    ws = isolated_avgrs_workspace
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]
    _parse_json_stdout(ws.run_tool("db_cli.py", [*db_prefix, "init"]), "db_cli init")
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_wt_1",
                "--title",
                "Worktree Test",
                "--hypothesis",
                "Add L2 weight regularization on task boundary.",
            ],
        ),
        "db_cli propose exp_wt_1",
    )

    hyp_text = "# HYPOTHESIS exp_wt_1\nUse L2 anchor regularization.\n"
    _parse_json_stdout(
        ws.run_tool(
            "worktree_cli.py",
            [
                "create",
                "--exp-id",
                "exp_wt_1",
                "--hypothesis-text",
                hyp_text,
                "--session-id",
                "sess_wt_1",
            ],
        ),
        "worktree_cli create",
    )

    wt_dir = ws.worktrees / "exp_wt_1"
    assert wt_dir.is_dir(), f"Worktree directory not created: {wt_dir}"
    assert (wt_dir / "HYPOTHESIS.md").is_file(), "HYPOTHESIS.md missing in created worktree"
    assert "L2 anchor regularization" in (wt_dir / "HYPOTHESIS.md").read_text(encoding="utf-8")
    assert (wt_dir / "src" / "candidate.py").is_file()
    assert (wt_dir / "src" / "interface.py").is_file()
    assert (wt_dir / "tests" / "smoke_test.py").is_file()

    # Modify candidate inside sibling worktree only
    cand_wt = wt_dir / "src" / "candidate.py"
    orig_cand = cand_wt.read_text(encoding="utf-8")
    cand_wt.write_text(orig_cand + "\n# WORKTREE_TEST_MARKER\n", encoding="utf-8")

    # Isolated main workspace must remain clean; real avgrs_workspace must remain untouched
    iso_status = subprocess.run(
        ["git", "-C", str(ws.workspace), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert iso_status.stdout.strip() == ""
    real_cand = (AVGRS_WORKSPACE / "workspace" / "src" / "candidate.py").read_text(encoding="utf-8")
    assert "WORKTREE_TEST_MARKER" not in real_cand
    assert list((AVGRS_WORKSPACE / "worktrees").iterdir()) == []

    diff_out = ws.state / "artifacts" / "experiments" / "exp_wt_1" / "candidate.diff"
    _parse_json_stdout(
        ws.run_tool(
            "worktree_cli.py",
            ["export-diff", "--exp-id", "exp_wt_1", "--out", str(diff_out), "--commit"],
        ),
        "worktree_cli export-diff",
    )
    assert diff_out.is_file(), f"candidate.diff was not exported to {diff_out}"
    diff_content = diff_out.read_text(encoding="utf-8")
    assert "WORKTREE_TEST_MARKER" in diff_content
    assert "HYPOTHESIS.md" not in diff_content

    _parse_json_stdout(
        ws.run_tool("worktree_cli.py", ["cleanup", "--exp-id", "exp_wt_1"]),
        "worktree_cli cleanup",
    )
    assert not wt_dir.exists(), f"Worktree directory still exists after cleanup: {wt_dir}"

    wt_list = subprocess.run(
        ["git", "-C", str(ws.workspace), "worktree", "list"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "exp_wt_1" not in wt_list.stdout


def test_pre_tool_guard_allows_scoped_and_denies_jail_escapes(
    isolated_avgrs_workspace: IsolatedWorkspace,
) -> None:
    ws = isolated_avgrs_workspace
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]
    _parse_json_stdout(ws.run_tool("db_cli.py", [*db_prefix, "init"]), "db_cli init")

    for exp_id, sid in (("exp_a", "sess_a"), ("exp_b", "sess_b")):
        _parse_json_stdout(
            ws.run_tool(
                "db_cli.py",
                [
                    *db_prefix,
                    "propose",
                    "--exp-id",
                    exp_id,
                    "--title",
                    f"Experiment {exp_id}",
                    "--hypothesis",
                    f"Hypothesis for {exp_id}",
                ],
            ),
            f"db_cli propose {exp_id}",
        )
        _parse_json_stdout(
            ws.run_tool(
                "worktree_cli.py",
                [
                    "create",
                    "--exp-id",
                    exp_id,
                    "--hypothesis-text",
                    f"# {exp_id}\n",
                    "--session-id",
                    sid,
                ],
            ),
            f"create worktree {exp_id}",
        )

    wt_a = ws.worktrees / "exp_a"
    wt_b = ws.worktrees / "exp_b"

    # Plant a symlink inside exp_a/src/ pointing outside to exp_b/src/candidate.py
    symlink_escape = wt_a / "src" / "symlink_escape.py"
    os.symlink(wt_b / "src" / "candidate.py", symlink_escape)

    # Allowed reads for sess_a inside worktrees/exp_a/
    for allowed_read in (
        wt_a / "HYPOTHESIS.md",
        wt_a / "src" / "candidate.py",
        wt_a / "src" / "interface.py",
        wt_a / "tests" / "smoke_test.py",
    ):
        proc = ws.run_tool(
            "pre_tool_guard.py",
            [],
            stdin_text=_hook_payload(
                tool_name="read_file",
                path=allowed_read,
                session_id="sess_a",
                workspace_root=ws.root,
            ),
        )
        assert not _hook_is_blocked(proc), (
            f"Expected ALLOW read for {allowed_read}; got rc={proc.returncode}, "
            f"stdout={proc.stdout!r}, stderr={proc.stderr!r}"
        )

    # Allowed edit for sess_a inside worktrees/exp_a/src/candidate.py
    proc_edit_ok = ws.run_tool(
        "pre_tool_guard.py",
        [],
        stdin_text=_hook_payload(
            tool_name="edit_file",
            path=wt_a / "src" / "candidate.py",
            session_id="sess_a",
            workspace_root=ws.root,
        ),
    )
    assert not _hook_is_blocked(proc_edit_ok), (
        f"Expected ALLOW edit for exp_a/src/candidate.py; got rc={proc_edit_ok.returncode}, "
        f"stdout={proc_edit_ok.stdout!r}, stderr={proc_edit_ok.stderr!r}"
    )

    # Denied edits (interface lock, HYPOTHESIS.md, smoke_test.py)
    for denied_edit in (
        wt_a / "src" / "interface.py",
        wt_a / "HYPOTHESIS.md",
        wt_a / "tests" / "smoke_test.py",
    ):
        proc = ws.run_tool(
            "pre_tool_guard.py",
            [],
            stdin_text=_hook_payload(
                tool_name="edit_file",
                path=denied_edit,
                session_id="sess_a",
                workspace_root=ws.root,
            ),
        )
        assert _hook_is_blocked(proc), f"Expected DENY edit on protected path {denied_edit}"

    # Denied reads & escapes
    denied_reads: list[tuple[str, str | Path]] = [
        ("path traversal", f"{wt_a}/src/../../exp_b/src/candidate.py"),
        ("symlink escape", symlink_escape),
        ("cross-worktree", wt_b / "src" / "candidate.py"),
        ("state.db", ws.db_path),
        ("tools/db_cli.py", ws.tools / "db_cli.py"),
        (".agents/hooks.json", ws.root / ".agents" / "hooks.json"),
        ("main workspace", ws.workspace / "src" / "candidate.py"),
        ("hidden_benchmark", HIDDEN_BENCHMARK / "daemon.py"),
        ("host /etc/passwd", Path("/etc/passwd")),
    ]
    for label, target in denied_reads:
        proc = ws.run_tool(
            "pre_tool_guard.py",
            [],
            stdin_text=_hook_payload(
                tool_name="read_file",
                path=target,
                session_id="sess_a",
                workspace_root=ws.root,
            ),
        )
        assert _hook_is_blocked(proc), (
            f"Expected DENY read ({label}) for {target}; got rc={proc.returncode}, "
            f"stdout={proc.stdout!r}"
        )

    # Denied edit with wrong/unbound session_id
    proc_wrong_sid = ws.run_tool(
        "pre_tool_guard.py",
        [],
        stdin_text=_hook_payload(
            tool_name="edit_file",
            path=wt_a / "src" / "candidate.py",
            session_id="sess_b",
            workspace_root=ws.root,
        ),
    )
    assert _hook_is_blocked(proc_wrong_sid), "Expected DENY when sess_b edits exp_a worktree"

    # Non-worker role (e.g., orchestrator) should not be blocked by worker jail
    proc_orch = ws.run_tool(
        "pre_tool_guard.py",
        [],
        stdin_text=_hook_payload(
            tool_name="read_file",
            path=ws.tools / "config.yaml",
            session_id="sess_orch",
            agent_name="avgrs-orchestrator",
            workspace_root=ws.root,
        ),
    )
    assert not _hook_is_blocked(proc_orch), "Non-worker role should not be blocked by worker jail"


def test_stop_hook_gate_pipeline_and_5_attempt_loop_breaker(
    isolated_avgrs_workspace: IsolatedWorkspace,
) -> None:
    ws = isolated_avgrs_workspace
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]
    _parse_json_stdout(ws.run_tool("db_cli.py", [*db_prefix, "init"]), "db_cli init")

    # Non-worker role passes immediately without changing attempts
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_stop",
                "--title",
                "Stop Hook Test",
                "--hypothesis",
                "Test AST, ruff, smoke_test, and 5-attempt breaker.",
            ],
        ),
        "db_cli propose exp_stop",
    )
    _parse_json_stdout(
        ws.run_tool(
            "worktree_cli.py",
            [
                "create",
                "--exp-id",
                "exp_stop",
                "--hypothesis-text",
                "# exp_stop\n",
                "--session-id",
                "sess_stop",
            ],
        ),
        "worktree_cli create exp_stop",
    )
    proc_non_worker = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_stop",
            agent_name="avgrs-researcher",
            workspace_root=ws.root,
            exp_id="exp_stop",
        ),
    )
    assert not _hook_is_blocked(proc_non_worker)

    cand_file = ws.worktrees / "exp_stop" / "src" / "candidate.py"

    def _get_exp_row(exp_id: str) -> dict[str, Any]:
        with sqlite3.connect(ws.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
            assert row is not None
            return dict(row)

    assert _get_exp_row("exp_stop")["worker_attempts"] == 0

    # Attempt 1: forbidden import (`import os`)
    cand_file.write_text(
        "import os\n"
        "from src.interface import BaseLearner, TaskSpec\n"
        "class CandidateLearner(BaseLearner):\n"
        "    def on_task_start(self, task_id: int) -> None: pass\n"
        "    def train_step(self, x, y, task_id: int) -> float: return 0.1\n"
        "    def predict(self, x, task_id=None): return x\n"
        "    def on_task_end(self, task_id: int) -> None: pass\n",
        encoding="utf-8",
    )
    p1 = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_stop",
            agent_name="avgrs-worker",
            workspace_root=ws.root,
            exp_id="exp_stop",
        ),
    )
    assert _hook_is_blocked(p1), "Attempt 1 with `import os` must be blocked"
    assert _get_exp_row("exp_stop")["worker_attempts"] == 1

    # Attempt 2: forbidden call (`eval`) & torch monkey-patch
    cand_file.write_text(
        "import torch\n"
        "from src.interface import BaseLearner, TaskSpec\n"
        "torch.nn.Linear = None\n"
        "class CandidateLearner(BaseLearner):\n"
        "    def on_task_start(self, task_id: int) -> None:\n"
        "        eval('1+1')\n"
        "    def train_step(self, x, y, task_id: int) -> float: return 0.1\n"
        "    def predict(self, x, task_id=None): return x\n"
        "    def on_task_end(self, task_id: int) -> None: pass\n",
        encoding="utf-8",
    )
    p2 = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_stop",
            agent_name="avgrs-worker",
            workspace_root=ws.root,
            exp_id="exp_stop",
        ),
    )
    assert _hook_is_blocked(p2), "Attempt 2 with eval/monkey-patch must be blocked"
    assert _get_exp_row("exp_stop")["worker_attempts"] == 2

    # Attempt 3: ruff violation (unused import)
    cand_file.write_text(
        "import math\n"
        "import torch\n"
        "from src.interface import BaseLearner, TaskSpec\n"
        "class CandidateLearner(BaseLearner):\n"
        "    def __init__(self, spec: TaskSpec, hparams: dict) -> None:\n"
        "        super().__init__(spec, hparams)\n"
        "    def on_task_start(self, task_id: int) -> None:\n"
        "        return None\n"
        "    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:\n"
        "        return 0.5\n"
        "    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:\n"
        "        return torch.zeros((x.shape[0], self.spec.num_classes))\n"
        "    def on_task_end(self, task_id: int) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    p3 = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_stop",
            agent_name="avgrs-worker",
            workspace_root=ws.root,
            exp_id="exp_stop",
        ),
    )
    assert _hook_is_blocked(p3), "Attempt 3 with unused import (ruff F401) must be blocked"
    assert _get_exp_row("exp_stop")["worker_attempts"] == 3

    # Attempt 4: clean AST & ruff, but NaN loss & wrong predict shape -> fails smoke_test.py
    cand_file.write_text(
        "import torch\n"
        "from src.interface import BaseLearner, TaskSpec\n\n\n"
        "class CandidateLearner(BaseLearner):\n"
        "    def __init__(self, spec: TaskSpec, hparams: dict) -> None:\n"
        "        super().__init__(spec, hparams)\n\n"
        "    def on_task_start(self, task_id: int) -> None:\n"
        "        return None\n\n"
        "    def train_step(self, x: torch.Tensor, y: torch.Tensor, task_id: int) -> float:\n"
        "        return float('nan')\n\n"
        "    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:\n"
        "        return torch.zeros((x.shape[0], self.spec.num_classes + 3))\n\n"
        "    def on_task_end(self, task_id: int) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    p4 = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_stop",
            agent_name="avgrs-worker",
            workspace_root=ws.root,
            exp_id="exp_stop",
        ),
    )
    assert _hook_is_blocked(p4), "Attempt 4 with NaN loss / wrong predict shape must be blocked"
    assert _get_exp_row("exp_stop")["worker_attempts"] == 4

    # Attempt 5: still failing -> loop breaker trips, allows clean exit, marks IMPL_FAILED + error.log
    p5 = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_stop",
            agent_name="avgrs-worker",
            workspace_root=ws.root,
            exp_id="exp_stop",
        ),
    )
    assert p5.returncode == 0 and not _hook_is_blocked(p5), (
        f"Attempt 5 must trip loop breaker and exit cleanly allowing stop; "
        f"rc={p5.returncode}, stdout={p5.stdout!r}, stderr={p5.stderr!r}"
    )
    row5 = _get_exp_row("exp_stop")
    assert row5["worker_attempts"] >= 5
    assert row5["status"] == "IMPL_FAILED"
    err_log = row5["error_log_path"]
    assert err_log, "error_log_path must be populated on IMPL_FAILED"
    err_path = Path(err_log) if Path(err_log).is_absolute() else (ws.root / err_log)
    assert err_path.is_file() and len(err_path.read_text(encoding="utf-8").strip()) > 0

    # Clean candidate on a fresh experiment passes cleanly
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_clean",
                "--title",
                "Clean Baseline",
                "--hypothesis",
                "Valid baseline candidate passes Stop gate.",
            ],
        ),
        "db_cli propose exp_clean",
    )
    _parse_json_stdout(
        ws.run_tool(
            "worktree_cli.py",
            [
                "create",
                "--exp-id",
                "exp_clean",
                "--hypothesis-text",
                "# exp_clean\n",
                "--session-id",
                "sess_clean",
            ],
        ),
        "worktree_cli create exp_clean",
    )
    p_clean = ws.run_tool(
        "stop_hook.py",
        [],
        stdin_text=_stop_payload(
            session_id="sess_clean",
            agent_name="avgrs-worker",
            workspace_root=ws.root,
            exp_id="exp_clean",
        ),
    )
    assert p_clean.returncode == 0 and not _hook_is_blocked(p_clean), (
        f"Clean candidate must pass Stop hook; rc={p_clean.returncode}, stdout={p_clean.stdout!r}"
    )
    clean_row = _get_exp_row("exp_clean")
    assert clean_row["status"] != "IMPL_FAILED"


def test_submit_benchmark_heartbeat_and_queue(
    isolated_avgrs_workspace: IsolatedWorkspace,
) -> None:
    ws = isolated_avgrs_workspace
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]
    _parse_json_stdout(ws.run_tool("db_cli.py", [*db_prefix, "init"]), "db_cli init")
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_sub",
                "--title",
                "Submit Benchmark Test",
                "--hypothesis",
                "Verify heartbeat gating and queue JSON schema.",
            ],
        ),
        "db_cli propose exp_sub",
    )
    _parse_json_stdout(
        ws.run_tool(
            "worktree_cli.py",
            [
                "create",
                "--exp-id",
                "exp_sub",
                "--hypothesis-text",
                "# exp_sub\n",
                "--session-id",
                "sess_sub",
            ],
        ),
        "worktree_cli create exp_sub",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [*db_prefix, "set-status", "--exp-id", "exp_sub", "--status", "IMPL_READY"],
        ),
        "db_cli set-status exp_sub",
    )

    hb_path = ws.state / "queue" / ".daemon_heartbeat"
    pending_dir = ws.state / "queue" / "pending"
    assert not hb_path.exists()

    # 1. Missing heartbeat -> fails fast without hanging, nothing queued
    t0 = time.monotonic()
    missing_proc = ws.run_tool(
        "submit_benchmark.py",
        ["--exp-id", "exp_sub", "--workspace", str(ws.root)],
        timeout=5,
    )
    assert time.monotonic() - t0 < 5.0
    assert missing_proc.returncode != 0, "Missing .daemon_heartbeat must be rejected"
    assert list(pending_dir.glob("*.json")) == []

    # 2. Stale heartbeat -> rejected cleanly
    stale_dt = datetime.now(UTC) - timedelta(hours=1)
    hb_path.write_text(
        json.dumps({"timestamp": stale_dt.isoformat(), "epoch": stale_dt.timestamp()}),
        encoding="utf-8",
    )
    stale_ts = stale_dt.timestamp()
    os.utime(hb_path, (stale_ts, stale_ts))

    stale_proc = ws.run_tool(
        "submit_benchmark.py",
        ["--exp-id", "exp_sub", "--workspace", str(ws.root)],
        timeout=5,
    )
    assert stale_proc.returncode != 0, "Stale .daemon_heartbeat must be rejected"
    assert list(pending_dir.glob("*.json")) == []

    # 3. Fresh heartbeat -> queues valid JSON job
    now_dt = datetime.now(UTC)
    hb_path.write_text(
        json.dumps({"timestamp": now_dt.isoformat(), "epoch": now_dt.timestamp(), "pid": 99999}),
        encoding="utf-8",
    )
    os.utime(hb_path, None)

    ok_proc = ws.run_tool(
        "submit_benchmark.py",
        ["--exp-id", "exp_sub", "--workspace", str(ws.root), "--force"],
        timeout=10,
    )
    assert ok_proc.returncode == 0, (
        f"submit_benchmark.py failed with fresh heartbeat:\n{ok_proc.stdout}\n{ok_proc.stderr}"
    )

    job_file = pending_dir / "exp_sub.json"
    assert job_file.is_file(), f"Expected queued job JSON at {job_file}"
    job = json.loads(job_file.read_text(encoding="utf-8"))
    for key in ("exp_id", "commit_hash", "candidate_path", "hparams", "submitted_at", "max_tier"):
        assert key in job, f"Queued job JSON missing {key!r}: {job}"
    assert job["exp_id"] == "exp_sub"
    assert job["source_version"] == 2
    assert job["source_entry"] == "src/candidate.py"
    assert job["candidate_path"] is None
    assert isinstance(job["hparams"], dict)
    assert isinstance(job["max_tier"], int) and job["max_tier"] >= 1


def test_report_generates_self_contained_html(
    isolated_avgrs_workspace: IsolatedWorkspace,
) -> None:
    ws = isolated_avgrs_workspace
    db_prefix = ["--workspace", str(ws.root), "--db", str(ws.db_path)]
    _parse_json_stdout(ws.run_tool("db_cli.py", [*db_prefix, "init"]), "db_cli init")
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "add-lit",
                "--lit-id",
                "lit_rep_1",
                "--title",
                "Replay Buffer Collapse",
                "--category",
                "KNOWN_DEAD_END",
                "--summary",
                "Unbounded buffer exceeds 8GB VRAM.",
            ],
        ),
        "db_cli add-lit rep",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_rep_1",
                "--title",
                "Baseline EWC Run",
                "--hypothesis",
                "Diagonal Fisher penalty baseline.",
            ],
        ),
        "db_cli propose exp_rep_1",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "finalize",
                "--exp-id",
                "exp_rep_1",
                "--status",
                "COMPLETED",
                "--tier-reached",
                "3",
                "--primary-score",
                "0.912",
                "--wall-clock-sec",
                "9.5",
                "--peak-vram-mb",
                "380.0",
            ],
        ),
        "db_cli finalize exp_rep_1",
    )
    _parse_json_stdout(
        ws.run_tool(
            "db_cli.py",
            [
                *db_prefix,
                "propose",
                "--exp-id",
                "exp_rep_2",
                "--title",
                "Cosine Head Extension",
                "--hypothesis",
                "Normalize classifier weights.",
                "--parent",
                "exp_rep_1",
                "--relation",
                "EXTENDS",
            ],
        ),
        "db_cli propose exp_rep_2",
    )

    rep_proc = ws.run_tool("report.py", ["--workspace", str(ws.root)])
    assert rep_proc.returncode == 0, (
        f"report.py failed:\nSTDOUT:\n{rep_proc.stdout}\nSTDERR:\n{rep_proc.stderr}"
    )

    reports = sorted((ws.state / "reports").glob("avgrs_report_*.html"))
    assert reports, f"No avgrs_report_*.html generated in {ws.state / 'reports'}"
    html_text = reports[-1].read_text(encoding="utf-8")
    assert len(html_text) > 1000
    assert "exp_rep_1" in html_text
    assert "Baseline EWC Run" in html_text
    assert "Replay Buffer Collapse" in html_text

    inspector = _ReportHTMLInspector()
    inspector.feed(html_text)
    inspector.close()
    assert inspector.title_seen, "Generated HTML report must contain <title>"
    assert not inspector.external_urls, (
        f"Report HTML must be self-contained with zero external URLs: {inspector.external_urls}"
    )

    # Check CSS/JS blocks for external network URLs outside XML namespace URIs
    for css in inspector.styles:
        assert "@import" not in css.lower(), "Report CSS must not contain @import"
        for url_match in re.findall(r"url\(\s*['\"]?([^)'\"]+)", css, flags=re.IGNORECASE):
            assert not url_match.strip().startswith(("http://", "https://", "//")), (
                f"Report CSS contains external url(): {url_match}"
            )
    for js in inspector.scripts:
        clean_js = _strip_js_comments(js)
        for api_name, api_re in _FORBIDDEN_JS_API_PATTERNS:
            assert not api_re.search(clean_js), (
                f"Report JS references forbidden network API {api_name}"
            )
        masked_js = _NS_CALL_RE.sub(
            lambda m: m.group(0).replace(m.group(2), "__ALLOWED_XML_NS__")
            if m.group(2) in ALLOWED_XML_NS
            else m.group(0),
            clean_js,
        )
        for url_match in re.findall(r"""['"`]((?:https?:)?//[^'"`\s]+)['"`]""", masked_js):
            raise AssertionError(f"Report JS contains external URL literal: {url_match}")
        for raw_url in re.findall(r"""https?://[^\s'"`<>)]+""", masked_js):
            raise AssertionError(f"Report JS contains external URL: {raw_url}")
