"""Run a disposable AVGRS server for the project's four Codex MCP connections."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from avgrs.server.__main__ import main


if __name__ == "__main__":
    # Never import real actors or grant the public conformance admin account.
    for key in list(os.environ):
        if key.startswith("AVGRS_") and key.endswith("_TOKEN"):
            del os.environ[key]
    for role in ("auditor", "evidencer", "reviewer", "disputer"):
        os.environ[f"AVGRS_{role.upper()}_TOKEN"] = f"lab-{role}"

    with TemporaryDirectory(prefix="avgrs-mcp-") as directory:
        root = Path(directory)
        main([
            "--host", "127.0.0.1",
            "--port", "18080",
            "--db-path", str(root / "lab.sqlite3"),
            "--blob-root", str(root / "blobs"),
            "--mcp",
            "--auto-approve",
        ])
