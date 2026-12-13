"""Tests for tier-normalized selection and disjoint research assignments."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from avgrs_workspace.tools import db_cli, selector


class SelectorTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.workspace = Path(tmp)
        self.db_path = self.workspace / "state" / "state.db"
        self.db_path.parent.mkdir()
        self.conn = self.enterContext(closing(sqlite3.connect(self.db_path)))
        self.conn.executescript(db_cli.SCHEMA_SQL)
        self.exp_count = 0
        self.lit_count = 0

    def experiment(self, title, *, tier=1, score=0.5, status="COMPLETED", parent=None, relation="EXTENDS", verified=True):
        self.exp_count += 1
        exp_id = f"exp_{self.exp_count:04d}"
        with self.conn:
            self.conn.execute(
                """INSERT INTO experiments
                   (exp_id, title, hypothesis, status, tier_reached, primary_score, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                (exp_id, title, title, status, tier, score),
            )
            if parent is not None:
                self.conn.execute(
                    """INSERT INTO edges (src_exp_id, dst_exp_id, relation, created_at)
                       VALUES (?, ?, ?, CURRENT_TIMESTAMP)""",
                    (parent, exp_id, relation),
                )
        if status == "COMPLETED" and verified:
            sources = {1: "mnist", 2: "cifar10", 3: "cifar100"}
            telemetry = {
                "experiment_id": exp_id, "status": status, "benchmark_mode": "real", "tier_reached": tier,
                "primary_score": score,
                "composite_score": round((tier - 1) + score, 6),
                "tiers": {f"tier{i}": {"data_source": sources[i], "primary_score": score,
                                       "pass_threshold": 0.5, "epochs_per_task": 1} for i in range(1, tier + 1)},
            }
            path = self.telemetry_path(exp_id)
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(telemetry), encoding="utf-8")
        return exp_id

    def telemetry_path(self, exp_id):
        return self.workspace / "state" / "artifacts" / "experiments" / exp_id / "telemetry.json"

    def literature(self, title, category):
        self.lit_count += 1
        lit_id = f"lit_{self.lit_count:04d}"
        with self.conn:
            self.conn.execute(
                """INSERT INTO literature (lit_id, title, category, summary, created_at)
                   VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (lit_id, title, category, title),
            )
        return lit_id

    def link(self, exp_id, lit_id):
        with self.conn:
            self.conn.execute("INSERT INTO experiment_literature VALUES (?, ?)", (exp_id, lit_id))

    def select(self, batch_size=3, **kwargs):
        return selector.select_batch_seeds(batch_size, workspace_root=self.workspace, **kwargs)

    def test_cold_start_assigns_distinct_root_directives(self):
        slots = self.select(15)
        self.assertEqual(len(slots), 15)
        self.assertEqual(len({slot["directive"] for slot in slots}), 15)
        self.assertTrue(all(slot["primary_exp_id"] is None for slot in slots))

    def test_recovery_supersedes_old_scores_and_blocks_revival_until_validated(self):
        valid = self.experiment("Valid")
        old = self.experiment("Superseded", score=0.95)
        path = self.telemetry_path(old)
        marker = path.with_name("loader_recovery.json")
        marker.write_text(json.dumps({"original_run_id": "old", "run_id": "new"}))
        data = json.loads(path.read_text())
        data["run_id"] = "old"
        path.write_text(json.dumps(data))
        self.assertEqual(self.select(1)[0]["primary_exp_id"], valid)
        retry = self.experiment("Child", status="IMPL_FAILED", parent=old)
        for i in range(5):
            self.experiment(f"Active {i}", status="IN_PROGRESS")
        for status in ("QUEUED", "RUNNING", "FAILED", "ABORTED"):
            with self.conn:
                self.conn.execute("UPDATE experiments SET status=? WHERE exp_id=?", (status, old))
            if status in ("QUEUED", "RUNNING"):
                with self.assertRaisesRegex(ValueError, "awaiting a benchmark"):
                    db_cli.propose_experiment("Stale", "Proposal", parent=valid, secondary_parent=old,
                                              relation="COMBINES", workspace_root=self.workspace)
                self.assertFalse(db_cli.reopen_for_retry(retry, workspace_root=self.workspace)["reopened"])
            for slot in self.select(6):
                self.assertTrue({old, retry}.isdisjoint({slot["primary_exp_id"], slot["secondary_exp_id"]}))
        with self.conn:
            self.conn.execute("UPDATE experiments SET status='COMPLETED' WHERE exp_id=?", (old,))
        data["run_id"] = "new"
        path.write_text(json.dumps(data))
        self.assertEqual(self.select(1)[0]["primary_exp_id"], valid)
        data["provenance"] = {"loader_version": 2}
        path.write_text(json.dumps(data))
        self.assertEqual(self.select(1)[0]["primary_exp_id"], old)

    def test_higher_tier_wins_exploitation_with_lower_raw_score(self):
        self.experiment("Higher raw score", tier=1, score=0.8)
        tier_two = self.experiment("Higher tier", tier=2, score=0.4)
        slot, = self.select(1)
        self.assertEqual(slot["strategy"], "EXPLOIT")
        self.assertEqual(slot["primary_exp_id"], tier_two)

    def test_unknown_scores_do_not_seed_any_strategy(self):
        legacy = self.experiment("Legacy", tier=3, score=1, verified=False)
        for reason in ("invalid-json", "synthetic", "wrong-data", "wrong-score", "wrong-id", "aborted"):
            exp = self.experiment(reason, tier=3, score=1)
            path = self.telemetry_path(exp)
            data = json.loads(path.read_text())
            if reason == "invalid-json":
                path.write_text("{")
                continue
            if reason == "synthetic":
                data["benchmark_mode"] = "synthetic"
            elif reason == "wrong-data":
                data["tiers"]["tier1"]["data_source"] = "synthetic"
            elif reason == "wrong-score":
                data["tiers"]["tier3"]["primary_score"] = 0.3
            elif reason == "wrong-id":
                data["experiment_id"] = legacy
            else:
                data["status"] = "ABORTED"
            path.write_text(json.dumps(data))
        self.assertTrue(all(slot["strategy"] == "COLD_START" for slot in self.select()))
        good = self.experiment("Real", tier=1, score=0.1)
        slots = self.select(10)
        self.assertEqual([slot["primary_exp_id"] for slot in slots], [good, None])
        self.assertEqual(slots[1]["strategy"], "NOVEL_ROOT")

    def test_explicit_relative_and_absolute_telemetry_locations(self):
        for index, relative in enumerate((True, False)):
            exp = self.experiment(f"Relocated {index}", score=index / 10)
            path = self.workspace / f"relocated-{index}.json"
            self.telemetry_path(exp).rename(path)
            reference = path.relative_to(self.workspace) if relative else path
            with self.conn:
                self.conn.execute("UPDATE experiments SET telemetry_path=? WHERE exp_id=?", (str(reference), exp))
            self.assertEqual(self.select(1)[0]["primary_exp_id"], exp)

    def test_stale_revision_and_rounding_of_the_score(self):
        exp = self.experiment("Reevaluated", score=0.123457)
        path = self.telemetry_path(exp)
        telemetry = json.loads(path.read_text())
        with self.conn:
            self.conn.execute("UPDATE experiments SET commit_hash=?, primary_score=? WHERE exp_id=?",
                              ("abc", 0.1234567, exp))
        telemetry["commit_hash"] = "previous"
        path.write_text(json.dumps(telemetry))
        self.assertEqual(self.select(1)[0]["strategy"], "COLD_START")
        telemetry["commit_hash"] = "abc"
        path.write_text(json.dumps(telemetry))
        self.assertEqual(self.select(1)[0]["primary_exp_id"], exp)

    def test_active_children_shift_ucb_toward_frontier(self):
        self.experiment("Best", tier=3, score=0.9)
        explored = self.experiment("Slightly stronger", tier=2, score=0.6)
        leaf = self.experiment("Slightly weaker", tier=2, score=0.5)
        self.assertEqual(self.select(3)[1]["primary_exp_id"], explored)
        self.experiment("First child", status="IN_PROGRESS", parent=explored)
        self.experiment("Second child", status="QUEUED", parent=explored)
        self.assertEqual(self.select(3)[1]["primary_exp_id"], leaf)
        self.assertEqual(self.select(3, ucb_c=0)[1]["primary_exp_id"], explored)

    def test_dead_end_link_does_not_disqualify_seed(self):
        dead_end = self.experiment("Linked dead end", tier=3)
        valid = self.experiment("Unlinked experiment", tier=2)
        self.link(dead_end, self.literature("Dead end", "KNOWN_DEAD_END"))
        first, second, novel = self.select(3)
        self.assertEqual(first["strategy"], "EXPLOIT")
        self.assertEqual(first["primary_exp_id"], dead_end)
        self.assertEqual(first["relation"], "PIVOTS_FROM")
        self.assertEqual(second["primary_exp_id"], valid)
        self.assertEqual(second["relation"], "EXTENDS")
        self.assertEqual(novel["strategy"], "NOVEL_ROOT")
        self.assertIsNone(novel["primary_exp_id"])

    def test_exploit_penalizes_heavily_branched_seeds(self):
        hub = self.experiment("Hub", tier=3, score=0.31)
        sibling = self.experiment("Fresh sibling", tier=3, score=0.30)
        self.assertEqual(self.select(1)[0]["primary_exp_id"], hub)
        for index in range(5):
            self.experiment(f"Hub child {index}", tier=1, score=0.1, parent=hub)
        self.assertEqual(self.select(1)[0]["primary_exp_id"], sibling)
        self.assertEqual(self.select(1, child_penalty=0)[0]["primary_exp_id"], hub)
        # The penalty never lets a lower tier leapfrog a higher one.
        lower_tier = self.experiment("Lower tier", tier=2, score=0.99)
        for index in range(5):
            self.experiment(f"Sibling child {index}", tier=1, score=0.1, parent=sibling)
        self.assertNotEqual(self.select(1)[0]["primary_exp_id"], lower_tier)

    def test_cli_emits_json_and_prioritizes_unlinked_literature(self):
        for title in ("Consolidation", "Replay", "Prototypes", "Distillation"):
            self.experiment(title)
        linked = self.literature("Linked prior art", "RELATED_PRIOR_ART")
        unlinked = self.literature("Unlinked prior art", "RELATED_PRIOR_ART")
        first = self.select(1)[0]["primary_exp_id"]
        self.link(first, linked)
        before = self.db_path.read_bytes()
        proc = subprocess.run(
            [sys.executable, selector.__file__, "--workspace", str(self.workspace), "--batch-size", "4"],
            check=True, capture_output=True, text=True,
        )
        slots = json.loads(proc.stdout)
        self.assertEqual(slots, self.select(4))
        self.assertEqual(slots[2]["target_lit_id"], unlinked)
        self.assertEqual(slots[3]["strategy"], "NOVEL_ROOT")
        non_null = [slot["primary_exp_id"] for slot in slots if slot["primary_exp_id"] is not None]
        self.assertEqual(len(non_null), 3)
        self.assertEqual(len(set(non_null)), 3)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_combines_reserves_two_unused_seeds_from_different_lineages(self):
        first = self.experiment("Strongest", tier=3, score=0.9)
        sibling_parent = self.experiment("Historical root", status="FAILED")
        left = self.experiment("First branch", tier=2, score=0.8, parent=sibling_parent)
        sibling = self.experiment("Second branch", tier=2, score=0.7, parent=sibling_parent)
        self.experiment("Frontier", tier=3, score=0.8)
        right = self.experiment("Independent lineage", tier=2, score=0.6)
        slots = self.select(5)
        combined = slots[2]
        self.assertEqual(slots[0]["primary_exp_id"], first)
        self.assertEqual(combined["relation"], "COMBINES")
        self.assertEqual((combined["primary_exp_id"], combined["secondary_exp_id"]), (left, right))
        self.assertEqual(slots[3]["primary_exp_id"], sibling)
        self.assertEqual(slots[4]["strategy"], "NOVEL_ROOT")
        seeds = [
            slot[key] for slot in slots for key in ("primary_exp_id", "secondary_exp_id") if slot[key]
        ]
        self.assertEqual(len(seeds), len(set(seeds)))

    def test_can_recover_an_aborted_branch_and_read_telemetry(self):
        parent = self.experiment("Strong lineage", tier=3, score=0.9)
        self.experiment("Other lineage")
        aborted = self.experiment("Memory pressure", status="ABORTED", parent=parent)
        path = self.telemetry_path(aborted)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "experiment_id": aborted, "benchmark_mode": "real", "status": "ABORTED",
            "abort_reason": "BENCHMARK_OOM",
            "tiers": {"tier1": {"avg_accuracy": 0.4, "forgetting": 0.3, "plasticity_drop_task": 0}},
        }), encoding="utf-8")
        second_phase = self.select(4)[2]
        self.assertEqual(second_phase["primary_exp_id"], aborted)
        self.assertEqual(second_phase["relation"], "PIVOTS_FROM")
        self.assertEqual(second_phase["hints"], [
            "tier 1 average accuracy: 40.0%",
            "forgetting-mitigation (replay/regularization)", "plasticity/capacity bottleneck",
        ])
        telemetry = json.loads(path.read_text())
        telemetry["benchmark_mode"] = "synthetic"
        path.write_text(json.dumps(telemetry))
        self.assertNotIn(aborted, [slot["primary_exp_id"] for slot in self.select(4)])

    def test_reserves_novel_root_slot_for_batch_size_at_least_two(self):
        best = self.experiment("Best", tier=2, score=0.7)
        self.experiment("Second", tier=1, score=0.6)
        single = self.select(1)
        self.assertEqual([slot["strategy"] for slot in single], ["EXPLOIT"])
        self.assertEqual(single[0]["primary_exp_id"], best)

        pair = self.select(2)
        self.assertEqual([slot["strategy"] for slot in pair], ["EXPLOIT", "NOVEL_ROOT"])
        self.assertEqual(pair[0]["primary_exp_id"], best)
        self.assertIsNone(pair[1]["primary_exp_id"])
        self.assertIsNone(pair[1]["secondary_exp_id"])
        self.assertEqual(pair[1]["relation"], "EXTENDS")

        self.experiment("Another root", tier=1, score=0.5)
        pair_next = self.select(2)
        self.assertNotEqual(pair_next[1]["directive"], pair[1]["directive"])

    def test_revives_failed_experiments_every_eight_total_ranked_farthest_first(self):
        root = self.experiment("Root", tier=1, score=0.4)
        best = self.experiment("Best", tier=3, score=0.9, parent=root)
        hop1_failed = self.experiment("Near failed", status="FAILED", parent=best)
        other_child = self.experiment("Other child", tier=2, score=0.6, parent=root)
        hop3_failed = self.experiment("Far connected failed", status="IMPL_FAILED", parent=other_child)
        self.experiment("Filler 1", tier=1, score=0.5, parent=other_child)
        disconnected_failed = self.experiment("Disconnected failed", status="FAILED")

        # Only 7 experiments total: revival slot is not due yet.
        self.assertNotIn("REVIVE_FAILED", [slot["strategy"] for slot in self.select(4)])

        # 8th experiment triggers the first revival milestone.
        self.experiment("Filler 2", tier=1, score=0.5, parent=root)

        # Disconnected failed node is farthest (infinite graph distance) from best.
        slots_4 = self.select(4)
        self.assertEqual(
            [slot["strategy"] for slot in slots_4],
            ["EXPLOIT", "EXPLORE_UCB", "REVIVE_FAILED", "NOVEL_ROOT"],
        )
        self.assertEqual(slots_4[2]["primary_exp_id"], disconnected_failed)
        self.assertEqual(slots_4[2]["relation"], "PIVOTS_FROM")

        # Check batch sizes 1, 2, 3 at the milestone.
        self.assertEqual([slot["strategy"] for slot in self.select(1)], ["EXPLOIT"])
        self.assertEqual([slot["strategy"] for slot in self.select(2)], ["EXPLOIT", "REVIVE_FAILED"])
        self.assertEqual([slot["strategy"] for slot in self.select(3)], ["EXPLOIT", "REVIVE_FAILED", "NOVEL_ROOT"])

        # Registering the revived experiment satisfies the first milestone (8..15).
        self.experiment("Revived disconnected", tier=2, score=0.7, parent=disconnected_failed, relation="PIVOTS_FROM")
        self.assertNotIn("REVIVE_FAILED", [slot["strategy"] for slot in self.select(4)])

        # Reach 16 experiments total to trigger the second revival milestone.
        while self.exp_count < 16:
            self.experiment(f"Milestone filler {self.exp_count}", tier=1, score=0.3, parent=root)

        # Among remaining connected failed nodes, hop3_failed (dist 3 from best) beats hop1_failed (dist 1).
        second_revival = [slot for slot in self.select(4) if slot["strategy"] == "REVIVE_FAILED"]
        self.assertEqual(len(second_revival), 1)
        self.assertEqual(second_revival[0]["primary_exp_id"], hop3_failed)
        self.assertEqual(second_revival[0]["relation"], "PIVOTS_FROM")

        # Reviving hop3_failed and reaching 24 experiments selects hop1_failed next.
        self.experiment("Revived hop3", tier=2, score=0.6, parent=hop3_failed, relation="PIVOTS_FROM")
        while self.exp_count < 24:
            self.experiment(f"Milestone filler {self.exp_count}", tier=1, score=0.3, parent=root)

        third_revival = [slot for slot in self.select(4) if slot["strategy"] == "REVIVE_FAILED"]
        self.assertEqual(len(third_revival), 1)
        self.assertEqual(third_revival[0]["primary_exp_id"], hop1_failed)

    def test_revive_skips_failed_experiments_with_non_failed_child(self):
        best = self.experiment("Best", tier=3, score=0.9)
        fixed_extends = self.experiment("Fixed via extends", status="FAILED", parent=best)
        self.experiment("Completed fix", tier=2, score=0.7, parent=fixed_extends, relation="EXTENDS")

        fixed_in_progress = self.experiment("Fixed in progress", status="IMPL_FAILED", parent=best)
        self.experiment("Active fix", status="IN_PROGRESS", parent=fixed_in_progress, relation="EXTENDS")

        fixed_combines = self.experiment("Fixed via combines", status="FAILED", parent=best)
        queued_child = self.experiment("Queued combine", status="QUEUED", parent=best, relation="COMBINES")
        with self.conn:
            self.conn.execute(
                """INSERT INTO edges (src_exp_id, dst_exp_id, relation, created_at)
                   VALUES (?, ?, 'COMBINES', CURRENT_TIMESTAMP)""",
                (fixed_combines, queued_child),
            )

        still_broken = self.experiment("Still broken", status="FAILED", parent=best)
        self.experiment("Aborted follow-up", status="ABORTED", parent=still_broken, relation="EXTENDS")

        revivals = [slot for slot in self.select(4) if slot["strategy"] == "REVIVE_FAILED"]
        self.assertEqual(len(revivals), 1)
        self.assertEqual(revivals[0]["primary_exp_id"], still_broken)
        self.assertNotIn("skip_research", revivals[0])

    def test_impl_failed_revival_sets_skip_research_and_consumes_milestone(self):
        root = self.experiment("Root", tier=2, score=0.6)
        for index in range(6):
            self.experiment(f"Completed {index}", tier=1, score=0.4, parent=root)
        impl_failed = self.experiment("Impl failed", status="IMPL_FAILED", parent=root)

        slots = self.select(4)
        revivals = [slot for slot in slots if slot["strategy"] == "REVIVE_FAILED"]
        self.assertEqual(len(revivals), 1)
        self.assertEqual(revivals[0]["primary_exp_id"], impl_failed)
        self.assertEqual(revivals[0]["relation"], "PIVOTS_FROM")
        self.assertTrue(revivals[0]["skip_research"])

        reopened = db_cli.reopen_for_retry(impl_failed, db_path=self.db_path, workspace_root=self.workspace)
        self.assertEqual(reopened, {"reopened": True, "exp_id": impl_failed, "parent_exp_id": root})

        # Even if the direct retry fails again, the milestone is consumed and it is not re-picked.
        db_cli.finalize_experiment(impl_failed, "IMPL_FAILED", db_path=self.db_path, workspace_root=self.workspace)
        self.assertNotIn("REVIVE_FAILED", [slot["strategy"] for slot in self.select(4)])

        # Even after another 8 experiments, an already-directly-revived experiment is not retried again.
        while self.exp_count < 16:
            self.experiment(f"Milestone filler {self.exp_count}", tier=1, score=0.3, parent=root)
        self.assertNotIn("REVIVE_FAILED", [slot["strategy"] for slot in self.select(4)])


if __name__ == "__main__":
    unittest.main()
