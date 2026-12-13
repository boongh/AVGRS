"""Size accounting shared by worker edits, Stop checks, and committed handoffs."""

import subprocess
from pathlib import Path

from ._common import AgentError


def check_sizes(sizes, single, combined):
    editable = {name: size for name, size in sizes.items() if name != "src/interface.py"}
    for name, size in editable.items():
        if size > single:
            raise AgentError(f"SOURCE_FILE_SIZE_EXCEEDED artifact={name} actual_bytes={size} limit_bytes={single}")
    total = sum(editable.values())
    if total > combined:
        raise AgentError(f"REPO_SIZE_EXCEEDED artifact=src actual_bytes={total} limit_bytes={combined}")
    return total


def source_sizes(root):
    src = root / "src"
    if src.is_symlink() or not src.is_dir():
        raise AgentError("Missing or linked src directory")
    sizes = {}
    for path in src.rglob("*"):
        name = path.relative_to(root)
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise AgentError(f"Invalid source entry: {name}")
        if path.is_file() and "__pycache__" not in name.parts and path.suffix != ".pyc":
            sizes[name.as_posix()] = path.stat().st_size
    return sizes


def committed_files(repo, revision):
    listing = subprocess.run(
        ["git", "-C", str(repo), "--no-replace-objects", "ls-tree", "-rlz", revision, "--", "src/"],
        capture_output=True, check=True,
    )
    files = {}
    for record in listing.stdout.split(b"\0"):
        if not record:
            continue
        meta, raw = record.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        path = Path(raw.decode())
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise AgentError(f"Invalid committed source entry: {path}")
        files[path.as_posix()] = (oid.decode(), int(size))
    return files
