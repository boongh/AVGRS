"""Local CPU checks. Run directly beside the standalone Colab script."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_0739_memory_study as study
import torch
from torch import nn


def tiny_model(num_classes: int) -> nn.Module:
    return nn.Sequential(
        nn.AdaptiveAvgPool2d((2, 2)), nn.Flatten(), nn.Linear(12, num_classes)
    )


class MemoryStudyTest(unittest.TestCase):
    def test_policies_and_storage(self) -> None:
        jobs, grid = study.plan()
        self.assertEqual(len(jobs), 7)
        self.assertEqual(sum(len(j["variants"]) for j in jobs), 15)
        with patch.object(study, "STAGES", (3, 4)):
            jobs, grid = study.plan()
        for result in grid:
            if result["status"] == "infeasible":
                self.assertEqual(result["method"], "cls_er")
                self.assertLess(result["cap_mib"], 144)
                continue
            self.assertLessEqual(result["planned_bytes"], result["cap_mib"] * study.MIB)
        for k in range(1, 11):
            kept = set()
            for task in range(10):
                now = set(study.retained(task, k))
                self.assertLessEqual(len(now), k)
                self.assertIn(task, now)
                self.assertTrue(now.issubset(kept | {task}))
                kept = now
            self.assertEqual(len(kept), k)
        sample = {
            "w": torch.randn(10, 64),
            "bn": torch.randn(4),
            "count": torch.tensor(1),
        }
        q = study.pack(sample, "int8")
        self.assertEqual(study.nbytes(q), 640 + 40 + 16 + 8)
        self.assertLessEqual(
            (sample["w"] - study.unpack(q)["w"]).abs().max(),
            sample["w"].abs().max() / 254 + 1e-6,
        )

    def test_full_history_matches_focus(self) -> None:
        src = Path(__file__).resolve().parents[2] / "pick-2026-12-14/run_0739_focus.py"
        spec = importlib.util.spec_from_file_location("previous", src)
        assert spec and spec.loader
        previous = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(previous)
        series = {}
        for t in range(10):
            series[t] = torch.randn(50, 100)
            features = study.sparse_features(series, t)
            torch.testing.assert_close(
                features, previous.history_features(list(series.values()))
            )
            y = torch.arange(50) % ((t + 1) * 10)
            torch.testing.assert_close(
                study.fit_calibration(features, y, study.HISTORY_INITIAL),
                previous.fit_calibration(
                    previous.history_features(list(series.values())),
                    y,
                    previous.HISTORY_INITIAL,
                ),
            )

    def test_resume(self) -> None:
        # Generate the cap and compression choices using actual ResNet sizes.
        with patch.multiple(
            study,
            QUICK_SMOKE_TEST=True,
            EPOCHS=2,
            TASKS=3,
            STAGES=(1, 2, 3),
            SCREEN_SIZES=(500,),
            CAPS_MIB=(48,),
            CAP_METHODS=(study.TWIN, study.BALANCED),
            AMP=False,
            DEVICE=torch.device("cpu"),
        ):
            jobs, grid = study.plan()
            torch.manual_seed(1)
            train = [
                (
                    torch.randint(256, (60, 3, 32, 32), dtype=torch.uint8),
                    torch.arange(i * 10, i * 10 + 10).repeat_interleave(6),
                )
                for i in range(3)
            ]
            tests = [(x[::6], y[::6]) for x, y in train]
            saver = study.atomic_save_checkpoint

            def stop(path: Path, state: dict) -> None:
                saver(path, state)
                if state.get("epoch") == 1 and len(state["history"]) == 1:
                    raise InterruptedError

            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(study, "MammothCifarResNet18", tiny_model),
            ):
                for job in jobs:
                    with self.subTest(key=job["key"]):
                        runs = []
                        for mode in ("clean", "resume"):
                            root = Path(tmp) / mode
                            with patch.multiple(
                                study,
                                CHECKPOINTS=root / "checkpoints",
                                CACHE=root / "research",
                                RESULTS=root / "results",
                            ):
                                if mode == "resume":
                                    with (
                                        patch.object(
                                            study, "atomic_save_checkpoint", stop
                                        ),
                                        self.assertRaises(InterruptedError),
                                    ):
                                        study.run(job, train, tests)
                                state = study.run(job, train, tests)
                                runs.append(state["history"])
                                study.publish(job, state)
                                self.assertEqual(
                                    len(study.read_group(job)), len(job["variants"])
                                )
                                file = study.result_path(
                                    job, next(iter(job["variants"]))
                                )
                                bad = json.loads(file.read_text())
                                bad["accuracy_matrix_cil"][0][0] = -1
                                file.write_text(json.dumps(bad))
                                self.assertEqual(study.read_group(job), [])
                                study.publish(job, state)
                        self.assertEqual(*runs)
                with patch.object(study, "RESULTS", Path(tmp) / "resume" / "results"):
                    study.report(jobs, grid, {j["key"]: "complete" for j in jobs})
                    text = (study.RESULTS / "paired_by_budget.csv").read_text()
                    self.assertIn("48,balanced_er,0,1,", text)
                    self.assertEqual(len(text.splitlines()), 2)
                    self.assertEqual(
                        len(
                            (study.RESULTS / "experiment_times.csv")
                            .read_text()
                            .splitlines()
                        ),
                        len(jobs) + 1,
                    )


if __name__ == "__main__":
    torch.set_num_threads(2)
    unittest.main()
