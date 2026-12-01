"""Check that the offline report's leaders, charts and tables use tier-specific evidence."""

import json
import re
from pathlib import Path

from avgrs_workspace.tools import db_cli, report


def test_report_compares_verified_results_within_each_evaluated_tier(tmp_path: Path) -> None:
    db_cli.init_db(workspace_root=tmp_path)
    for exp_id, scores, mode, status in (
        ("exp_easy", [0.80], "real", "COMPLETED"),
        ("exp_hard", [0.65, 0.40], "real", "COMPLETED"),
        ("exp_old", [0.99], None, "COMPLETED"),
        ("exp_smoke", [0.98], "synthetic", "SYNTHETIC"),
        ("exp_aborted", [0.97], "real", "ABORTED"),
    ):
        db_cli.propose_experiment(title=exp_id, hypothesis=exp_id, exp_id=exp_id, workspace_root=tmp_path)
        db_cli.finalize_experiment(
            exp_id, status, tier_reached=len(scores), primary_score=scores[-1], workspace_root=tmp_path,
        )
        if mode is None:
            continue
        path = tmp_path / "state" / "artifacts" / "experiments" / exp_id / "telemetry.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "experiment_id": exp_id, "benchmark_mode": mode, "status": status, "tier_reached": len(scores),
            "primary_score": scores[-1],
            "tiers": {
                f"tier{i}": {
                    "data_source": dataset if mode == "real" else "synthetic",
                    "primary_score": score, "epochs_per_task": 2, "pass_threshold": 0.55,
                }
                for i, (dataset, score) in enumerate(zip(("mnist", "cifar10"), scores), start=1)
            },
        }), encoding="utf-8")

    output = Path(report.generate_report(workspace_root=tmp_path)["report_path"]).read_text(encoding="utf-8")

    def section(section_id):
        return output.split(f'<section id="{section_id}">', 1)[1].split("</section>", 1)[0]

    snapshot = section("executive-snapshot")
    assert re.search(r'Tier 2 leader</div><div class="kpi-val">0.4000</div><code>exp_hard', snapshot)
    assert re.search(r'Tier 1 leader</div><div class="kpi-val">0.8000</div><code>exp_easy', snapshot)
    tier_one, tier_two = section("tier-1"), section("tier-2")
    assert "Tier 1 (mnist)" in tier_one and "Tier 2 (cifar10)" in tier_two
    assert "COMPLETED · Unverified" in section("unranked")
    assert "exp_easy" not in tier_two
    assert "0.6500" in tier_one and "0.4000" not in tier_one
    assert tier_one.index("exp_easy") < tier_one.index("exp_hard")
    for exp_id in ("exp_old", "exp_smoke", "exp_aborted"):
        assert exp_id in section("unranked")
        assert exp_id not in snapshot + tier_one + tier_two
