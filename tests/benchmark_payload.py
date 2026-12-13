"""Simulate runner provenance from the snapshot mounted by a mocked daemon."""
import hashlib
from pathlib import Path


def runtime_provenance(command):
    mount = next(arg for arg in command if arg.endswith(":/candidate:ro"))
    root = Path(mount.removesuffix(":/candidate:ro"))
    return {
        "loader_version": 2,
        "source_entry": "src/candidate.py",
        "learner_module": "src.candidate",
        "learner_qualname": "CandidateLearner",
        "learner_file": "src/candidate.py",
        "source_hashes": {
            f"src/{p.relative_to(root).as_posix()}": hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*.py")
        },
    }
