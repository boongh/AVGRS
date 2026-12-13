"""Package parity and source provenance for pinned benchmark snapshots."""

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from hidden_benchmark import runner


def _snapshot(src: Path) -> Path:
    src.mkdir()
    (src / "interface.py").write_text("class BaseLearner: pass\n")
    entry = src / "candidate.py"
    entry.write_text(
        "from src.interface import BaseLearner\n"
        "class CandidateLearner(BaseLearner): pass\n"
        "class SpatialBranch: pass\n"
    )
    return entry


def test_package_registration_survives_and_is_isolated(tmp_path: Path, monkeypatch) -> None:
    # Experiment 116 imported the entry during package initialization and
    # replaced both classes in it. Match the normal smoke-test import.
    entry = _snapshot(tmp_path / "src")
    (entry.parent / "__init__.py").write_text(
        "from src import candidate\n"
        "class LocalEvidenceBranch(candidate.SpatialBranch): pass\n"
        "class CandidateLearner(candidate.CandidateLearner): pass\n"
        "candidate.SpatialBranch = LocalEvidenceBranch\n"
        "candidate.CandidateLearner = CandidateLearner\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with patch.dict(sys.modules):
        for name in list(sys.modules):
            if name == "src" or name.startswith("src."):
                del sys.modules[name]
        from src import candidate

        smoke_cls = candidate.CandidateLearner
        cls = runner._load_candidate_class(entry)
        assert cls.__module__ == smoke_cls.__module__ == "src"
        assert cls.__qualname__ == smoke_cls.__qualname__
        assert sys.modules["src.candidate"].SpatialBranch.__name__ == "LocalEvidenceBranch"
        assert cls is sys.modules["src"].CandidateLearner
        plain = _snapshot(tmp_path / "next")
        assert runner._load_candidate_class(plain).__module__ == "src.candidate"
        assert sys.modules["src.candidate"].SpatialBranch.__name__ == "SpatialBranch"


def test_telemetry_records_export_alias_and_late_imports(tmp_path: Path, monkeypatch) -> None:
    entry = _snapshot(tmp_path / "src")
    (entry.parent / "__init__.py").write_text(
        "from . import candidate\n"
        "class Evolved(candidate.CandidateLearner): pass\n"
        "candidate.Alias = candidate.CandidateLearner\n"
        "candidate.CandidateLearner = Evolved\n"
    )
    (entry.parent / "late.py").write_text("VALUE = 7\n")
    (entry.parent / "unused.py").write_text("raise RuntimeError()\n")

    def evaluate(learner_cls, **kwargs):
        from src import late

        assert late.VALUE == 7
        assert learner_cls.__name__ == "Evolved"
        return {"passed": True}

    monkeypatch.setitem(runner.TIER_LOADERS, 1, lambda **kwargs: None)
    monkeypatch.setattr(runner, "_evaluate_tier", evaluate)
    output = tmp_path / "out.json"
    with patch.dict(sys.modules):
        result = runner.run_benchmark(
            candidate_path=entry, exp_id="exp_test", commit_hash="abc",
            output_path=output, synthetic=True, device="cpu", max_tier=1,
        )
    assert result["status"] == "COMPLETED"
    assert json.loads(output.read_text())["provenance"] == {
        "loader_version": 2,
        "source_entry": "src/candidate.py",
        "learner_module": "src",
        "learner_qualname": "Evolved",
        "learner_file": "src/__init__.py",
        "source_hashes": {
            f"src/{file.name}": hashlib.sha256(file.read_bytes()).hexdigest()
            for file in entry.parent.glob("*.py") if file.name != "unused.py"
        },
    }


def test_bad_initializer_cannot_fall_back_to_original_learner(tmp_path: Path) -> None:
    entry = _snapshot(tmp_path / "src")
    (entry.parent / "__init__.py").write_text("raise RuntimeError('broken initializer')\n")
    with patch.dict(sys.modules):
        result = runner.run_benchmark(
            candidate_path=entry, exp_id="exp_test", commit_hash="abc",
            output_path=tmp_path / "out.json", synthetic=True, device="cpu",
        )
    assert result["status"] == "FAILED"
    assert "broken initializer" in result["abort_reason"]
    assert result["provenance"] is None
    assert result["primary_score"] is None


def test_nested_entry_reuses_parent_package(tmp_path: Path) -> None:
    root = tmp_path / "src"
    _snapshot(root)
    (root / "__init__.py").write_text("LABEL = 'source'\n")
    nested = root / "nested"
    nested.mkdir()
    (nested / "__init__.py").write_text("from .. import LABEL\n")
    entry = nested / "entry.py"
    entry.write_text(
        "from . import LABEL\n"
        "from ..interface import BaseLearner\n"
        "class CandidateLearner(BaseLearner): value = LABEL\n"
    )
    with patch.dict(sys.modules):
        assert runner._load_candidate_class(entry).value == "source"


def test_rebound_package_entry_cannot_silently_diverge(tmp_path: Path) -> None:
    entry = _snapshot(tmp_path / "src")
    (entry.parent / "__init__.py").write_text(
        "from . import candidate\n"
        "from . import interface as candidate\n"
    )
    with patch.dict(sys.modules), pytest.raises(ImportError, match="different entry"):
        runner._load_candidate_class(entry)
