"""Select disjoint research seeds from a read-only snapshot of the experiment graph."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict, deque
from contextlib import closing
from pathlib import Path
from typing import Any

if __package__:
    from ._common import load_config, resolve_path
    from .score_evidence import (
        load_telemetry,
        tier_composite_score,
        verified_tier_scores,
    )
else:
    from _common import load_config, resolve_path
    from score_evidence import (
        load_telemetry,
        tier_composite_score,
        verified_tier_scores,
    )

ACTIVE_STATUSES = {"PROPOSED", "IN_PROGRESS", "IMPL_READY", "QUEUED", "RUNNING"}
FAILED_STATUSES = {"FAILED", "IMPL_FAILED"}
PIVOT_RELATIONS = {"PIVOTS_FROM", "CONTRADICTS"}
DEFAULT_UCB_C = 0.35
# Quality points subtracted per log1p(child count). Within-tier scores sit in a
# narrow band, so a modest penalty is enough to rotate heavily-branched seeds out
# without letting a lower tier outrank a higher one.
DEFAULT_CHILD_PENALTY = 0.02
REVIVE_FAILED_EVERY = 8
ROOT_FAMILIES = (
    "Parameter regularization, such as importance-weighted consolidation",
    "Experience replay, focusing on bounded exemplar storage and sampling",
    "Modular parameter isolation, such as masks, adapters, or separate heads",
    "Gradient constraints or projection between current and earlier tasks",
    "Knowledge distillation from a snapshot of the preceding learner",
    "Feature prototypes or class statistics for incremental classification",
    "Generative replay using a compact learned model of earlier tasks",
    "Optimizer dynamics or learning-rate adaptation at task boundaries",
    "Online normalization or representation stabilization",
    "Input augmentation for transfer and retention across tasks",
    "Loss reweighting or logit calibration for class imbalance",
    "Self-supervised objectives for more transferable shared features",
)


def _diagnostic_hints(telemetry: dict[str, Any]) -> list[str]:
    tiers = telemetry.get("tiers")
    if not isinstance(tiers, dict):
        return []
    for tier_id in (3, 2, 1):
        tier = tiers.get(f"tier{tier_id}")
        if not isinstance(tier, dict):
            continue
        hints = []
        accuracy = tier.get("avg_accuracy")
        if isinstance(accuracy, (int, float)) and 0 <= accuracy <= 1:
            hints.append(f"tier {tier_id} average accuracy: {accuracy:.1%}")
        forgetting = tier.get("forgetting")
        if isinstance(forgetting, (int, float)) and forgetting > 0.15:
            hints.append("forgetting-mitigation (replay/regularization)")
        if tier.get("plasticity_drop_task") is not None:
            hints.append("plasticity/capacity bottleneck")
        return hints
    return []


def _root_directive(index: int) -> str:
    round_index, family_index = divmod(index, len(ROOT_FAMILIES))
    family = ROOT_FAMILIES[family_index]
    if round_index == 0:
        return family
    return f"{family}. Use an additional persistent state budget of {round_index * 16} KiB per task."


def select_batch_seeds(
    batch_size: int = 3,
    *,
    db_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
    ucb_c: float | None = None,
    child_penalty: float | None = None,
) -> list[dict[str, Any]]:
    """Assign research slots without writing to the database."""
    cfg = load_config(workspace_root)
    path = Path(db_path) if db_path is not None else resolve_path(cfg, "db_path")
    if ucb_c is None:
        ucb_c = float(cfg.get("ucb_c", DEFAULT_UCB_C))
    if child_penalty is None:
        child_penalty = float(cfg.get("child_penalty", DEFAULT_CHILD_PENALTY))
    if not math.isfinite(child_penalty) or child_penalty < 0:
        raise ValueError("child_penalty must be finite and nonnegative")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if not math.isfinite(ucb_c) or ucb_c < 0:
        raise ValueError("ucb_c must be finite and nonnegative")

    with closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        experiments = {
            exp["exp_id"]: dict(exp)
            for exp in conn.execute(
                """SELECT exp_id, status, tier_reached, primary_score, telemetry_path, commit_hash
                   FROM experiments ORDER BY exp_id"""
            )
        }
        edges = conn.execute(
            "SELECT src_exp_id, dst_exp_id, relation FROM edges"
        ).fetchall()
        dead_ends = {
            row["exp_id"]
            for row in conn.execute(
                """SELECT links.exp_id FROM experiment_literature AS links
                   JOIN literature AS lit USING (lit_id)
                   WHERE lit.category = 'KNOWN_DEAD_END'"""
            )
        }
        dead_end_lits = {
            str(row["lit_id"])
            for row in conn.execute(
                "SELECT lit_id FROM literature WHERE category = 'KNOWN_DEAD_END'"
            )
        }
        exp_lit_rows = conn.execute(
            "SELECT exp_id, lit_id FROM experiment_literature"
        ).fetchall()
        try:
            lit_edge_rows = conn.execute(
                "SELECT src_lit_id, dst_lit_id, relation FROM literature_edges"
            ).fetchall()
        except sqlite3.OperationalError:
            lit_edge_rows = []
        try:
            revival_rows = conn.execute(
                "SELECT exp_id FROM experiment_revivals"
            ).fetchall()
        except sqlite3.OperationalError:
            revival_rows = []
        direct_revival_count = len(revival_rows)
        direct_revived_ids = {str(row["exp_id"]) for row in revival_rows}
        unlinked_prior_art = conn.execute(
            """SELECT lit_id, title, category, summary FROM literature AS lit
               WHERE category IN ('RELATED_PRIOR_ART', 'KNOWN_BASELINE')
                 AND NOT EXISTS (SELECT 1 FROM experiment_literature AS links
                                 WHERE links.lit_id = lit.lit_id)
               ORDER BY CASE category WHEN 'RELATED_PRIOR_ART' THEN 0 ELSE 1 END, lit_id"""
        ).fetchall()

    artifacts = resolve_path(cfg, "experiments_artifacts_dir")
    workspace = cfg["workspace_root"]
    quality = {}
    for exp_id, exp in experiments.items():
        if exp["status"] == "COMPLETED" and exp["primary_score"] is not None:
            scores = verified_tier_scores(
                exp, load_telemetry(exp, workspace, artifacts)
            )
            if scores:
                tier = exp["tier_reached"]
                quality[exp_id] = tier_composite_score(tier, scores[tier])

    # Failed and aborted branches have their own revival paths outside of quality.
    # A direct implementation retry also checks out its original parent's commit.
    recovering = {
        exp_id for exp_id in experiments
        if exp_id not in quality and (artifacts / exp_id / "loader_recovery.json").exists()
    }
    lit_to_exps: dict[str, set[str]] = defaultdict(set)
    for row in exp_lit_rows:
        lit_to_exps[str(row["lit_id"])].add(str(row["exp_id"]))
    dead_end_lits = {
        lit_id for lit_id in dead_end_lits
        if not lit_to_exps[lit_id] or lit_to_exps[lit_id] - recovering
    }
    lit_degree: Counter[str] = Counter()
    lit_positive_neighbors: dict[str, set[str]] = defaultdict(set)
    lit_contradicted_by_dead_end: set[str] = set()
    for row in lit_edge_rows:
        src_l, dst_l, rel = str(row["src_lit_id"]), str(row["dst_lit_id"]), str(row["relation"])
        lit_degree[src_l] += 1
        lit_degree[dst_l] += 1
        if rel == "CONTRADICTS":
            if src_l in dead_end_lits:
                lit_contradicted_by_dead_end.add(dst_l)
            if dst_l in dead_end_lits:
                lit_contradicted_by_dead_end.add(src_l)
        else:
            lit_positive_neighbors[src_l].add(dst_l)
            lit_positive_neighbors[dst_l].add(src_l)

    def _prior_art_sort_key(row: sqlite3.Row) -> tuple[Any, ...]:
        lid = str(row["lit_id"])
        connected_quality = 0.0
        for neighbor_lid in lit_positive_neighbors.get(lid, ()):
            for exp_id in lit_to_exps.get(neighbor_lid, ()):
                if exp_id in quality and exp_id not in dead_ends:
                    connected_quality = max(connected_quality, quality[exp_id])
        return (
            1 if lid in lit_contradicted_by_dead_end else 0,
            0 if connected_quality > 0 else 1,
            -connected_quality,
            -lit_degree[lid],
            0 if row["category"] == "RELATED_PRIOR_ART" else 1,
            lid,
        )

    prior_art = min(unlinked_prior_art, key=_prior_art_sort_key, default=None)
    children_total = Counter(edge["src_exp_id"] for edge in edges)
    parents = defaultdict(set)
    neighbors: dict[str, set[str]] = defaultdict(set)
    pivots = set()
    revived_failed_targets: set[str] = set()
    has_non_failed_child: set[str] = set()
    for src, dst, relation in edges:
        parents[dst].add(src)
        neighbors[src].add(dst)
        neighbors[dst].add(src)
        if dst in experiments and experiments[dst]["status"] not in (
            FAILED_STATUSES | {"ABORTED"}
        ):
            has_non_failed_child.add(src)
        if relation in PIVOT_RELATIONS:
            pivots.add(src)
            if src in experiments and experiments[src]["status"] in FAILED_STATUSES:
                revived_failed_targets.add(dst)
    active_count = sum(
        exp["status"] in ACTIVE_STATUSES and exp_id not in recovering
        for exp_id, exp in experiments.items()
    )
    used: set[str] = set()
    slots: list[dict[str, Any]] = []

    def add_slot(
        strategy: str,
        primary: str | None = None,
        *,
        secondary: str | None = None,
        lit: sqlite3.Row | None = None,
        relation: str = "EXTENDS",
        directive: str,
        skip_research: bool = False,
    ) -> None:
        hints: list[str] = []
        for seed in (primary, secondary):
            if seed is not None:
                used.add(seed)
                children_total[seed] += 1
                hints.extend(
                    _diagnostic_hints(
                        load_telemetry(experiments[seed], workspace, artifacts)
                    )
                )
        if lit is not None:
            directive += (
                f" Target literature {lit['lit_id']}, {lit['title']}. {lit['summary']}"
            )
        entry: dict[str, Any] = {
            "slot_index": len(slots) + 1,
            "strategy": strategy,
            "primary_exp_id": primary,
            "secondary_exp_id": secondary,
            "target_lit_id": lit["lit_id"] if lit is not None else None,
            "relation": relation,
            "directive": directive,
            "hints": list(dict.fromkeys(hints)),
        }
        if skip_research:
            entry["skip_research"] = True
        slots.append(entry)

    if not quality:
        for index in range(batch_size):
            if index == 2 and prior_art is not None:
                add_slot(
                    "COLD_START",
                    lit=prior_art,
                    directive="Ground a root proposal in prior art.",
                )
            else:
                add_slot("COLD_START", directive=_root_directive(index))
        return slots

    by_quality = sorted(
        quality,
        key=lambda exp_id: (
            -quality[exp_id],
            -experiments[exp_id]["tier_reached"],
            exp_id,
        ),
    )

    def branching_penalty(seed: str) -> float:
        return child_penalty * math.log1p(children_total[seed])

    def by_penalized_quality() -> list[str]:
        # Recomputed on demand because add_slot bumps children_total.
        return sorted(
            quality,
            key=lambda exp_id: (
                -(quality[exp_id] - branching_penalty(exp_id)),
                children_total[exp_id],
                -experiments[exp_id]["tier_reached"],
                exp_id,
            ),
        )

    def relation_for(seed: str) -> str:
        if seed in dead_ends or (children_total[seed] >= 3 and seed not in pivots):
            return "PIVOTS_FROM"
        return "EXTENDS"

    def frontier_seed() -> str | None:
        exploration = ucb_c * math.sqrt(
            math.log1p(max(1, children_total.total() + active_count))
        )
        return min(
            (seed for seed in quality if seed not in used),
            key=lambda seed: (
                -(
                    quality[seed] / 3.0
                    + exploration / math.sqrt(1 + children_total[seed])
                    - branching_penalty(seed)
                ),
                children_total[seed],
                -experiments[seed]["tier_reached"],
                seed,
            ),
            default=None,
        )

    def recovery_seed() -> str | None:
        strong_parents = by_quality[: (len(by_quality) + 1) // 2]
        for parent in strong_parents:
            for exp_id, exp in experiments.items():
                if (
                    exp["status"] != "ABORTED"
                    or exp_id in recovering
                    or exp_id in pivots
                    or parent not in parents[exp_id]
                ):
                    continue
                telemetry = load_telemetry(exp, workspace, artifacts)
                if (
                    telemetry.get("benchmark_mode") != "real"
                    or telemetry.get("status") != "ABORTED"
                    or telemetry.get("experiment_id") != exp_id
                ):
                    continue
                reason = str(telemetry.get("abort_reason")).upper()
                if any(
                    token in reason for token in ("BENCHMARK_TIMEOUT", "VRAM", "OOM")
                ):
                    return exp_id
        return None

    def graph_distances(start: str) -> dict[str, int]:
        distances = {start: 0}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            next_dist = distances[node] + 1
            for neighbor in neighbors[node]:
                if neighbor not in distances:
                    distances[neighbor] = next_dist
                    queue.append(neighbor)
        return distances

    def revive_failed_seed() -> str | None:
        distances = graph_distances(by_quality[0])
        return min(
            (
                exp_id
                for exp_id, exp in experiments.items()
                if exp["status"] in FAILED_STATUSES
                and exp_id not in recovering
                and (exp["status"] != "IMPL_FAILED" or parents.get(exp_id, set()).isdisjoint(recovering))
                and exp_id not in pivots
                and exp_id not in has_non_failed_child
                and exp_id not in direct_revived_ids
                and exp_id not in used
            ),
            key=lambda exp_id: (
                0 if exp_id not in distances else 1,
                -distances.get(exp_id, 0),
                children_total[exp_id],
                exp_id,
            ),
            default=None,
        )

    revived_count = len(revived_failed_targets) + direct_revival_count
    revive_due = len(experiments) // REVIVE_FAILED_EVERY > revived_count
    failed_seed = revive_failed_seed() if revive_due else None
    reserve_revive = failed_seed is not None and batch_size >= 2
    reserve_novel = batch_size >= (3 if reserve_revive else 2)
    branch_budget = batch_size - int(reserve_novel) - int(reserve_revive)

    # Dead-end literature links are informational (relation_for pivots away from
    # them); they must not disqualify a seed, or nearly every node is excluded.
    exploit = next(iter(by_penalized_quality()), None)
    if exploit is not None and len(slots) < branch_budget:
        add_slot(
            "EXPLOIT",
            exploit,
            relation=relation_for(exploit),
            directive="Use the strongest completed benchmark evidence to guide the proposal. Iterate the solution based on this branch.",
        )
    if len(slots) < branch_budget and (seed := frontier_seed()) is not None:
        add_slot(
            "EXPLORE_UCB",
            seed,
            relation=relation_for(seed),
            directive="Explore this under-tested branch of the experiment graph.",
        )

    if len(slots) < branch_budget:
        seed = frontier_seed()
        if seed is not None and prior_art is not None:
            add_slot(
                "DIVERSITY_OR_PRIOR_ART",
                seed,
                lit=prior_art,
                relation=relation_for(seed),
                directive="Adapt the assigned prior art to this branch.",
            )
        else:
            candidates = [
                exp_id for exp_id in by_penalized_quality() if exp_id not in used
            ]
            pair = next(
                (
                    (left, right)
                    for index, left in enumerate(candidates)
                    for right in candidates[index + 1 :]
                    if left not in parents[right]
                    and right not in parents[left]
                    and parents[left].isdisjoint(parents[right])
                ),
                None,
            )
            if pair is not None:
                add_slot(
                    "DIVERSITY_OR_PRIOR_ART",
                    pair[0],
                    secondary=pair[1],
                    relation="COMBINES",
                    directive="Combine compatible mechanisms from the two assigned lineages.",
                )
            elif (recovery := recovery_seed()) is not None:
                add_slot(
                    "DIVERSITY_OR_PRIOR_ART",
                    recovery,
                    relation="PIVOTS_FROM",
                    directive="Recover this branch by reducing runtime or memory demand.",
                )
            elif seed is not None:
                add_slot(
                    "DIVERSITY_OR_PRIOR_ART",
                    seed,
                    relation=relation_for(seed),
                    directive="Explore an additional frontier in the experiment graph.",
                )

    while len(slots) < branch_budget and (seed := frontier_seed()) is not None:
        add_slot(
            "EXPLORE_UCB",
            seed,
            relation=relation_for(seed),
            directive="Explore this under-tested branch of the experiment graph.",
        )
    if reserve_revive:
        direct_impl_retry = experiments[failed_seed]["status"] == "IMPL_FAILED"
        directive = (
            "Retry implementation directly for this IMPL_FAILED experiment using its existing hypothesis."
            if direct_impl_retry
            else "Revive this failed experiment from a distant branch by diagnosing why it failed and proposing a corrected or cleaner variant that preserves its core idea."
        )
        add_slot(
            "REVIVE_FAILED",
            failed_seed,
            relation="PIVOTS_FROM",
            directive=directive,
            skip_research=direct_impl_retry,
        )
    if reserve_novel:
        root_count = sum(1 for exp_id in experiments if exp_id not in parents)
        add_slot(
            "NOVEL_ROOT",
            directive="Propose a novel disconnected root mechanism orthogonal to existing experiments. Focus on: "
            + _root_directive(root_count),
        )
    return slots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", help="Override the AVGRS workspace root")
    parser.add_argument("--db", help="Override the SQLite database path")
    parser.add_argument("--batch-size", type=int, default=3)
    parser.add_argument(
        "--ucb-c", type=float, help="Override the UCB exploration weight"
    )
    parser.add_argument(
        "--child-penalty",
        type=float,
        help="Override the per-log1p(children) quality penalty for branched seeds",
    )
    args = parser.parse_args()
    try:
        slots = select_batch_seeds(
            args.batch_size,
            db_path=args.db,
            workspace_root=args.workspace,
            ucb_c=args.ucb_c,
            child_penalty=args.child_penalty,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(slots))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
