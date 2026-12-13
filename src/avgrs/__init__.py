"""Console entry point for an editable AVGRS checkout."""

import sys
from pathlib import Path


def main(argv=None):
    workspace = Path(__file__).resolve().parents[2] / "avgrs_workspace"
    if not (workspace / "tools" / "cli.py").is_file():
        raise SystemExit("AVGRS needs an editable checkout. Install with pip install -e . at the repository root.")
    sys.path.insert(0, str(workspace))
    from tools.cli import main as run

    return run(argv)
