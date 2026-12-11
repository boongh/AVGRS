"""Tests for literature-to-literature links, graph traversal, harnesses, selector, and dashboard."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

WORKSPACE_TEMPLATE = Path(__file__).resolve().parents[1] / "avgrs_workspace"
if str(WORKSPACE_TEMPLATE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_TEMPLATE))

from avgrs_workspace.tools import (
    _common,
    agy_mcp,
    api_chat,
    codex_app_server,
    dashboard,
    db_cli,
    research_batch,
    selector,
    synthesis_queue,
)


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "avgrs"
    (ws / "tools").mkdir(parents=True)
    (ws / "state" / "artifacts" / "experiments").mkdir(parents=True)
    (ws / "state" / "queue" / "pending").mkdir(parents=True)
    (ws / "workspace" / "src").mkdir(parents=True)
    (ws / "worktrees").mkdir(parents=True)
    (ws / "tools" / "config.yaml").write_text(
        (WORKSPACE_TEMPLATE / "tools" / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    db_cli.init_db(workspace_root=ws)
    return ws


def test_get_context_top_k_keeps_best_and_worst_scored_neighbors(tmp_path):
    ws = _make_workspace(tmp_path)
    lit = db_cli.add_literature(
        title="Shared", category="RELATED_PRIOR_ART", summary="s", workspace_root=ws
    )["lit_id"]
    root = db_cli.propose_experiment(
        title="Root", hypothesis="r", lit_ids=[lit], workspace_root=ws
    )["exp_id"]
    children = [
        db_cli.propose_experiment(
            title=f"C{i}", hypothesis="c", parent=root, lit_ids=[lit], workspace_root=ws
        )["exp_id"]
        for i in range(9)
    ]
    unscored = db_cli.propose_experiment(
        title="Unscored", hypothesis="u", parent=root, workspace_root=ws
    )["exp_id"]
    with closing(sqlite3.connect(ws / "state" / "state.db")) as conn, conn:
        for i, exp_id in enumerate(children):
            # Child 8 is tier 3 with the lowest raw score: tier must outrank score.
            tier, score = (3, 0.01) if i == 8 else (2, i / 10)
            conn.execute(
                "UPDATE experiments SET tier_reached=?, primary_score=? WHERE exp_id=?",
                (tier, score, exp_id),
            )

    ctx = db_cli.get_context(root, hops=2, top_k=3, workspace_root=ws)
    kept = {n["exp_id"] for n in ctx["neighbors"]}
    assert kept == {children[8], children[7], children[6], children[0], children[1], children[2]}
    assert unscored not in kept
    assert ctx["omitted_neighbors"] == 4
    assert all(e["dst_exp_id"] in kept for e in ctx["edges"])
    lit_entry, = ctx["literature"]
    assert set(lit_entry["linked_exp_ids"]) == kept | {root}

    full = db_cli.get_context(root, hops=2, workspace_root=ws)
    assert len(full["neighbors"]) == 10
    assert "omitted_neighbors" not in full


def test_db_cli_literature_edges_and_traversal(tmp_path):
    ws = _make_workspace(tmp_path)
    lit_a = db_cli.add_literature(
        title="Dark Experience Replay",
        category="KNOWN_BASELINE",
        summary="Logit replay baseline.",
        source_ref="arxiv:2004.07211",
        workspace_root=ws,
    )["lit_id"]
    lit_b = db_cli.add_literature(
        title="DER++",
        category="RELATED_PRIOR_ART",
        summary="Adds ground-truth replay loss on top of DER.",
        source_ref="arxiv:2004.07211v2",
        workspace_root=ws,
    )["lit_id"]
    lit_c = db_cli.add_literature(
        title="Buffer Staleness Dead End",
        category="KNOWN_DEAD_END",
        summary="Logits go stale under rapid backbone drift.",
        workspace_root=ws,
    )["lit_id"]
    lit_d = db_cli.add_literature(
        title="Gradient Episodic Memory",
        category="RELATED_PRIOR_ART",
        summary="Gradient projection orthogonal to replay.",
        workspace_root=ws,
    )["lit_id"]

    edge1 = db_cli.add_literature_edge(
        lit_b, lit_a, "EXTENDS", rationale="DER++ extends DER", workspace_root=ws
    )
    assert edge1["created"] is True
    assert edge1["relation"] == "EXTENDS"

    # Idempotent duplicate insert
    edge1_dup = db_cli.add_literature_edge(lit_b, lit_a, "EXTENDS", workspace_root=ws)
    assert edge1_dup["created"] is False
    assert edge1_dup["id"] == edge1["id"]

    # Self-loop and invalid relation rejected
    with pytest.raises(ValueError, match="itself"):
        db_cli.add_literature_edge(lit_a, lit_a, "CITES", workspace_root=ws)
    with pytest.raises(ValueError, match="Invalid literature relation"):
        db_cli.add_literature_edge(lit_a, lit_b, "DEPENDS_ON", workspace_root=ws)

    db_cli.add_literature_edge(
        lit_c, lit_b, "CONTRADICTS", rationale="Fails under high drift", workspace_root=ws
    )
    db_cli.add_literature_edge(
        lit_d, lit_a, "COMPLEMENTS", rationale="Orthogonal constraint", workspace_root=ws
    )

    exp1 = db_cli.propose_experiment(
        title="DER++ trial",
        hypothesis="Test DER++",
        lit_ids=[lit_b],
        workspace_root=ws,
    )["exp_id"]

    # 1-hop literature context from lit_b sees lit_a and lit_c (not 2-hop lit_d)
    ctx1 = db_cli.get_literature_context(lit_b, hops=1, workspace_root=ws)
    assert ctx1["root_lit_id"] == lit_b
    assert {n["lit_id"] for n in ctx1["neighbors"]} == {lit_a, lit_c}
    # KNOWN_DEAD_END prioritized ahead of non-dead-end at same hop
    assert ctx1["neighbors"][0]["lit_id"] == lit_c
    assert len(ctx1["edges"]) == 2
    assert [e["exp_id"] for e in ctx1["linked_experiments"]] == [exp1]

    # 2-hop literature context from lit_b also reaches lit_d via lit_a
    ctx2 = db_cli.get_literature_context(lit_b, hops=2, workspace_root=ws)
    assert {n["lit_id"] for n in ctx2["neighbors"]} == {lit_a, lit_c, lit_d}
    hop_by_id = {n["lit_id"]: n["hop"] for n in ctx2["neighbors"]}
    assert hop_by_id[lit_d] == 2

    # max_nodes caps neighbors
    ctx_capped = db_cli.get_literature_context(lit_b, hops=2, max_nodes=2, workspace_root=ws)
    assert len(ctx_capped["neighbors"]) == 1
    assert ctx_capped["neighbors"][0]["lit_id"] == lit_c

    # Experiment context expands 1 hop into literature_edges by default
    exp_ctx = db_cli.get_context(exp1, hops=2, lit_hops=1, workspace_root=ws)
    assert {l["lit_id"] for l in exp_ctx["literature"]} == {lit_b}
    assert {l["lit_id"] for l in exp_ctx["related_literature"]} == {lit_a, lit_c}
    assert len(exp_ctx["literature_edges"]) == 2

    # lit_hops=0 disables expansion
    exp_ctx_no_lit = db_cli.get_context(exp1, hops=2, lit_hops=0, workspace_root=ws)
    assert exp_ctx_no_lit["related_literature"] == []
    assert exp_ctx_no_lit["literature_edges"] == []

    # CLI subcommands work end-to-end
    proc = subprocess.run(
        [
            sys.executable,
            str(WORKSPACE_TEMPLATE / "tools" / "db_cli.py"),
            "--workspace",
            str(ws),
            "lit-context",
            "--lit-id",
            lit_b,
            "--hops",
            "1",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["root_lit_id"] == lit_b
    assert {n["lit_id"] for n in cli_payload["neighbors"]} == {lit_a, lit_c}


def test_research_batch_and_synthesis_queue_persist_literature_links(tmp_path):
    ws = _make_workspace(tmp_path)
    lit_existing = db_cli.add_literature(
        title="Elastic Weight Consolidation",
        category="KNOWN_BASELINE",
        summary="Diagonal Fisher penalty.",
        source_ref="https://arxiv.org/abs/1612.00796",
        workspace_root=ws,
    )["lit_id"]

    # Exercise ResearchBatch._record_new_literature and _record_literature_links
    logs = []
    batch = object.__new__(research_batch.ResearchBatch)
    batch.root = ws
    batch.child_env = None
    batch.log = logs.append
    batch.cli = lambda tool, *args: json.loads(
        subprocess.run(
            [
                sys.executable,
                str(WORKSPACE_TEMPLATE / "tools" / f"{tool}.py"),
                "--workspace",
                str(ws),
                *args,
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )

    literature = {
        lit_existing: {
            "lit_id": lit_existing,
            "title": "Elastic Weight Consolidation",
            "source_ref": "https://arxiv.org/abs/1612.00796",
        }
    }
    registration = batch.prepare_registration(literature)
    lit_by_ref = registration["lit_by_source_ref"]
    lit_by_title = registration["lit_by_title"]

    parsed_new = research_batch._parse_new_literature(
        [
            {
                "title": "Online EWC",
                "category": "RELATED_PRIOR_ART",
                "summary": "Running-average Fisher consolidation.",
                "source_ref": "arxiv:1805.06370",
            },
            {
                "title": "Rotated EWC",
                "category": "RELATED_PRIOR_ART",
                "summary": "Rotates parameter space before diagonal Fisher.",
                "source_ref": "https://doi.org/10.5555/rotated-ewc",
            },
        ]
    )
    new_ids = batch._record_new_literature(parsed_new, literature, lit_by_ref, lit_by_title)
    assert len(new_ids) == 2

    parsed_links = research_batch._parse_literature_links(
        [
            {
                "src": "Online EWC",
                "dst": "arXiv:1612.00796",
                "relation": "EXTENDS",
                "rationale": "Amortizes per-task Fisher into one running estimate.",
            },
            {
                "src": "10.5555/rotated-ewc",
                "dst": "arxiv:1805.06370",
                "relation": "COMPLEMENTS",
                "rationale": "Can combine rotation with online Fisher.",
            },
            {
                "src": "Missing Paper",
                "dst": lit_existing,
                "relation": "CITES",
                "rationale": None,
            },
            {
                "src": lit_existing,
                "dst": lit_existing,
                "relation": "CITES",
                "rationale": None,
            },
        ]
    )
    recorded = batch._record_literature_links(parsed_links, literature, lit_by_ref, lit_by_title)
    assert len(recorded) == 2
    assert any("unresolved" in msg.lower() for msg in logs)
    assert any("self-referential" in msg.lower() for msg in logs)

    all_edges = db_cli.list_all_literature_edges(workspace_root=ws)
    assert len(all_edges) == 2
    assert {(e["src_lit_id"], e["dst_lit_id"], e["relation"]) for e in all_edges} == {
        (new_ids[0], lit_existing, "EXTENDS"),
        (new_ids[1], new_ids[0], "COMPLEMENTS"),
    }

    # SynthesisQueue.save persists literature_links atomically
    exp_id = db_cli.propose_experiment(
        title="Online EWC run",
        hypothesis="Test Online EWC",
        lit_ids=[new_ids[0]],
        workspace_root=ws,
    )["exp_id"]
    db_cli.finalize_experiment(
        exp_id, "COMPLETED", commit_hash="a" * 40, workspace_root=ws
    )
    cfg = _common.load_config(ws)
    queue = synthesis_queue.SynthesisQueue(cfg)
    with closing(db_cli.get_connection(workspace_root=ws)) as conn, conn:
        conn.execute(
            """INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at)
               VALUES (?, ?, ?, 0, 0)""",
            ("0" * 32, exp_id, "a" * 40),
        )
        job = conn.execute("SELECT * FROM synthesis_jobs WHERE run_id = ?", ("0" * 32,)).fetchone()
        queue.save(
            conn,
            job,
            {
                "writeup_markdown": "# Findings\nOnline EWC decayed too quickly.",
                "literature": [
                    {
                        "title": "Online EWC Decay Dead End",
                        "category": "KNOWN_DEAD_END",
                        "summary": "Gamma=0.5 erases task 1 knowledge.",
                    }
                ],
                "literature_links": [
                    {
                        "src": "Online EWC Decay Dead End",
                        "dst": new_ids[0],
                        "relation": "CONTRADICTS",
                        "rationale": "Fails under gamma=0.5.",
                    },
                    {
                        "src": "10.5555/rotated-ewc",
                        "dst": "arXiv:1612.00796",
                        "relation": "COMPLEMENTS",
                        "rationale": None,
                    },
                ],
            },
        )

    edges_after_synth = db_cli.list_all_literature_edges(workspace_root=ws)
    assert len(edges_after_synth) == 4
    assert any(
        e["src_lit_id"] == new_ids[1] and e["dst_lit_id"] == lit_existing
        and e["relation"] == "COMPLEMENTS"
        for e in edges_after_synth
    )
    assert any(
        e["dst_lit_id"] == new_ids[0] and e["relation"] == "CONTRADICTS"
        for e in edges_after_synth
    )


def test_harness_tool_validation_and_mcp_execution(tmp_path):
    ws = _make_workspace(tmp_path)
    lit1 = db_cli.add_literature(
        title="Paper A", category="KNOWN_BASELINE", summary="A", workspace_root=ws
    )["lit_id"]
    lit2 = db_cli.add_literature(
        title="Paper B", category="RELATED_PRIOR_ART", summary="B", workspace_root=ws
    )["lit_id"]
    db_cli.add_literature_edge(lit2, lit1, "EXTENDS", workspace_root=ws)

    # MCP role tools
    researcher_tool_names = {t["name"] for t in agy_mcp.role_tools("researcher")}
    assert "get_literature_context" in researcher_tool_names
    worker_tool_names = {t["name"] for t in agy_mcp.role_tools("worker")}
    assert "get_literature_context" not in worker_tool_names

    # Codex argument validation
    valid_codex = codex_app_server._validate_codex_tool_args(
        "get_literature_context", {"lit_id": lit1, "hops": 2, "max_nodes": 10}
    )
    assert valid_codex == {"lit_id": lit1, "hops": 2, "max_nodes": 10}
    assert codex_app_server._validate_codex_tool_args("get_literature_context", {"lit_id": ""}) is None
    assert codex_app_server._validate_codex_tool_args("get_literature_context", {"lit_id": lit1, "hops": 9}) is None

    # API argument validation
    valid_api = api_chat._validate_tool_arguments(
        "get_literature_context", {"lit_id": lit1, "hops": 1}
    )
    assert valid_api == {"lit_id": lit1, "hops": 1, "max_nodes": 15}
    with pytest.raises(ValueError):
        api_chat._validate_tool_arguments("get_literature_context", {"lit_id": lit1, "max_nodes": 100})

    # MCP execution
    raw = agy_mcp.run_tool(ws, "get_literature_context", {"lit_id": lit1, "hops": 1, "max_nodes": 15})
    parsed = json.loads(raw)
    assert parsed["root_lit_id"] == lit1
    assert [n["lit_id"] for n in parsed["neighbors"]] == [lit2]


def test_selector_prioritizes_connected_prior_art_and_demotes_dead_end_contradicted(tmp_path):
    ws = _make_workspace(tmp_path)
    # Create one completed high-scoring experiment linked to lit_base
    lit_base = db_cli.add_literature(
        title="Base Replay", category="KNOWN_BASELINE", summary="Base.", workspace_root=ws
    )["lit_id"]
    # Unlinked prior art #1 (lower lit_id, but contradicted by a dead end)
    lit_bad = db_cli.add_literature(
        title="Risky Prior Art", category="RELATED_PRIOR_ART", summary="Risky.", workspace_root=ws
    )["lit_id"]
    # Unlinked prior art #2 (middle lit_id, isolated)
    lit_iso = db_cli.add_literature(
        title="Isolated Prior Art", category="RELATED_PRIOR_ART", summary="Isolated.", workspace_root=ws
    )["lit_id"]
    # Unlinked prior art #3 (highest lit_id, but EXTENDS lit_base from our top experiment)
    lit_good = db_cli.add_literature(
        title="Strong Extension Prior Art", category="RELATED_PRIOR_ART", summary="Extends base.", workspace_root=ws
    )["lit_id"]
    lit_dead = db_cli.add_literature(
        title="Dead End Note", category="KNOWN_DEAD_END", summary="Fails.", workspace_root=ws
    )["lit_id"]

    db_cli.add_literature_edge(lit_dead, lit_bad, "CONTRADICTS", workspace_root=ws)
    db_cli.add_literature_edge(lit_good, lit_base, "EXTENDS", workspace_root=ws)

    # Create two completed experiments so EXPLOIT, EXPLORE_UCB, and DIVERSITY_OR_PRIOR_ART all get seeds
    for idx, (title, score, lit_ids) in enumerate(
        [
            ("Top Replay", 0.85, [lit_base]),
            ("Alt Seed", 0.65, []),
            ("Third Seed", 0.60, []),
        ],
        start=1,
    ):
        exp_id = db_cli.propose_experiment(
            title=title, hypothesis=title, lit_ids=lit_ids, workspace_root=ws
        )["exp_id"]
        t_dir = ws / "state" / "artifacts" / "experiments" / exp_id
        t_dir.mkdir(parents=True, exist_ok=True)
        t_path = t_dir / "telemetry.json"
        t_path.write_text(
            json.dumps(
                {
                    "experiment_id": exp_id,
                    "benchmark_mode": "real",
                    "status": "COMPLETED",
                    "tier_reached": 1,
                    "primary_score": score,
                    "tiers": {"tier1": {"avg_accuracy": score, "forgetting": 0.05, "passed": True}},
                }
            ),
            encoding="utf-8",
        )
        db_cli.finalize_experiment(
            exp_id,
            "COMPLETED",
            tier_reached=1,
            primary_score=score,
            telemetry_path=f"state/artifacts/experiments/{exp_id}/telemetry.json",
            workspace_root=ws,
        )

    slots = selector.select_batch_seeds(batch_size=4, workspace_root=ws)
    prior_art_slots = [s for s in slots if s["target_lit_id"] is not None]
    assert len(prior_art_slots) == 1
    assert prior_art_slots[0]["target_lit_id"] == lit_good

    # Now link lit_good so only lit_bad and lit_iso remain; lit_iso should beat dead-end-contradicted lit_bad
    db_cli.link_literature("exp_0001", [lit_good], workspace_root=ws)
    slots_after = selector.select_batch_seeds(batch_size=4, workspace_root=ws)
    prior_art_slots_after = [s for s in slots_after if s["target_lit_id"] is not None]
    assert len(prior_art_slots_after) == 1
    assert prior_art_slots_after[0]["target_lit_id"] == lit_iso


def test_dashboard_snapshot_exposes_literature_edges(tmp_path):
    ws = _make_workspace(tmp_path)
    lit1 = db_cli.add_literature(
        title="Base Paper", category="KNOWN_BASELINE", summary="Base.", workspace_root=ws
    )["lit_id"]
    lit2 = db_cli.add_literature(
        title="Follow-up Paper", category="RELATED_PRIOR_ART", summary="Follow-up.", workspace_root=ws
    )["lit_id"]
    db_cli.add_literature_edge(lit2, lit1, "EXTENDS", rationale="Adds regularization", workspace_root=ws)

    cfg = _common.load_config(ws)
    snap = dashboard.snapshot(cfg)
    lit_section = snap["literature"]
    assert len(lit_section["edges"]) == 1
    assert lit_section["edges"][0]["src_lit_id"] == lit2
    assert lit_section["edges"][0]["dst_lit_id"] == lit1
    assert lit_section["edges"][0]["relation"] == "EXTENDS"

    by_id = {item["lit_id"]: item for item in lit_section["items"]}
    assert by_id[lit2]["linked_lit_edges"] == [
        {"direction": "out", "lit_id": lit1, "relation": "EXTENDS", "rationale": "Adds regularization"}
    ]
    assert by_id[lit1]["linked_lit_edges"] == [
        {"direction": "in", "lit_id": lit2, "relation": "EXTENDS", "rationale": "Adds regularization"}
    ]
