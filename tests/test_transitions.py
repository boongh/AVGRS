"""Verify the reviewable graph and its relationship to historical DB statuses."""

from avgrs_workspace.tools.db_cli import VALID_STATUSES
from avgrs_workspace.tools.lifecycles.transitions import (
    BENCHMARK,
    BENCHMARK_TERMINAL,
    IMPLEMENTATION,
    RESEARCH,
    SYNTHESIS,
    TERMINAL,
)

GRAPH = RESEARCH | IMPLEMENTATION | BENCHMARK | SYNTHESIS


def test_graph_is_closed_reachable_and_has_no_dead_ends():
    assert len(GRAPH) == sum(map(len, (RESEARCH, IMPLEMENTATION, BENCHMARK, SYNTHESIS)))
    assert not GRAPH.keys() & TERMINAL
    reached = set()
    pending = {"select"}
    while pending:
        state = pending.pop()
        reached.add(state)
        if state not in TERMINAL:
            pending.update(set(GRAPH[state].values()) - reached)
    assert reached == GRAPH.keys() | TERMINAL

    exits = TERMINAL.copy()
    while more := {s for s, edges in GRAPH.items() if exits.intersection(edges.values())} - exits:
        exits.update(more)
    assert reached == exits


def trace(start, *outcomes):
    states = [start]
    for outcome in outcomes:
        states.append(GRAPH[states[-1]][outcome])
    return states


def test_only_approved_revisions_can_reach_the_daemon():
    assert {(s, event) for s, edges in GRAPH.items() for event, dest in edges.items() if dest == "submit"} == {
        ("inspect", "already_approved"), ("verify", "approved"),
    }
    assert trace("select", "fresh", "proposal", "registered", "IN_PROGRESS", "IMPL_READY",
                 "revise", "IMPL_READY", "approved", "submitted") == [
        "select", "research", "register", "inspect", "implement", "verify",
        "implement", "verify", "submit", "wait",
    ]
    assert trace("select", "resume", "already_approved", "submitted", "detached") == [
        "select", "inspect", "submit", "wait", "deferred",
    ]


def test_terminal_results_and_cleanup_recovery():
    assert BENCHMARK_TERMINAL <= set(VALID_STATUSES)
    for status in BENCHMARK_TERMINAL:
        assert trace("wait", status, "saved", "cleaned") == ["wait", "claim", "cleanup", "finished"]
    assert trace("wait", "timeout") == ["wait", "deferred"]
    assert trace("implement", "IMPL_FAILED", "inline", "writeup", "saved", "cleaned") == [
        "implement", "claim", "synthesize", "save", "cleanup", "finished",
    ]
