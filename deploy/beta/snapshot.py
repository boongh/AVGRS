"""Private cold snapshots of SQLite and its registered filesystem artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from storage import DATABASE, require_space


def regular_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected regular file: {path.name}")
    return info


def sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_verified(source: Path, destination: Path) -> None:
    db = source / DATABASE
    size = regular_file(db).st_size
    wal = db.with_name(f"{DATABASE}-wal")
    if wal.exists() or wal.is_symlink():
        size += regular_file(wal).st_size
    shm = db.with_name(f"{DATABASE}-shm")
    if shm.exists() or shm.is_symlink():
        regular_file(shm)
    require_space(destination, size)
    target_db = destination / DATABASE
    with (
        closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as original,
        closing(sqlite3.connect(target_db)) as target,
    ):
        original.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Snapshot failed SQLite integrity check")
        blobs = destination / "blobs"
        blobs.mkdir(mode=0o700)
        for digest, record in target.execute(
            "SELECT sha, data FROM blobs ORDER BY sha"
        ):
            copy_blob(source / "blobs", blobs, digest, record)
    for prefix in blobs.iterdir():
        sync(prefix)
    sync(blobs)
    sync(target_db)
    sync(destination)


def copy_blob(source: Path, destination: Path, digest: str, record: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid artifact digest in snapshot database")
    prefix = digest[:2]
    if source.is_symlink() or (source / prefix).is_symlink():
        raise ValueError("Artifact directories must not be symlinks")
    original = source / prefix / digest
    metadata = original.with_suffix(".json")
    tagged: object = json.loads(record)
    if (
        not isinstance(tagged, list)
        or len(tagged) != 2
        or tagged[0] != "BlobMetadata"
        or not isinstance(tagged[1], dict)
        or tagged[1].get("sha256") != digest
    ):
        raise ValueError(f"Invalid artifact record: {digest}")
    expected = tagged[1]
    size = regular_file(original).st_size
    if size != expected.get("size_bytes"):
        raise ValueError(f"Artifact size mismatch: {digest}")
    metadata_size = regular_file(metadata).st_size
    if metadata_size > 65536 or json.loads(metadata.read_text()) != expected:
        raise ValueError(f"Artifact metadata mismatch: {digest}")
    require_space(destination, size + metadata_size)
    target = destination / prefix / digest
    target.parent.mkdir(mode=0o700, exist_ok=True)
    shutil.copyfile(original, target)
    with target.open("rb") as content:
        if hashlib.file_digest(content, "sha256").hexdigest() != digest:
            raise ValueError(f"Artifact hash mismatch: {digest}")
    shutil.copyfile(metadata, target.with_suffix(".json"))
    sync(target)
    sync(target.with_suffix(".json"))


def backup(data: Path, destination: Path) -> None:
    if data == destination or data in destination.parents:
        raise ValueError("Backups must be outside the API data mount")
    if destination.exists() or destination.is_symlink():
        raise ValueError("Backup destination already exists")
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=destination.parent) as work:
        staged = Path(work) / "snapshot"
        staged.mkdir(mode=0o700)
        copy_verified(data, staged)
        staged.rename(destination)
        sync(destination.parent)


def restore(source: Path, data: Path) -> None:
    if any(path.name not in {".run.lock", "lost+found"} for path in data.iterdir()):
        raise ValueError("Restore requires an empty dedicated data mount")
    if {path.name for path in source.iterdir()} != {DATABASE, "blobs"}:
        raise ValueError(
            "Select a beta backup directory containing the database and blobs"
        )
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=data) as work:
        staged = Path(work)
        copy_verified(source, staged)
        (staged / "blobs").rename(data / "blobs")
        try:
            (staged / DATABASE).rename(data / DATABASE)
        except OSError:
            (data / "blobs").rename(staged / "blobs")
            raise
        sync(data)
