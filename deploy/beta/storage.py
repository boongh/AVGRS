"""Shared filesystem limits and lock for the beta operator and API."""

from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path

DATA_LIMIT = 10 * 1024**3
RESERVE = 512 * 1024**2
DATABASE = "avgrs.sqlite3"


def check_capacity(path: Path, *, mount_required: bool = False) -> None:
    if mount_required and not path.is_mount():
        raise ValueError("Beta data must be a dedicated filesystem mount")
    status = path.stat()
    if status.st_uid != os.getuid() or stat.S_IMODE(status.st_mode) != 0o700:
        raise ValueError("Beta data must be owned by the operator with mode 0700")
    space = os.statvfs(path)
    if space.f_blocks * space.f_frsize > DATA_LIMIT:
        raise ValueError("Beta data filesystem exceeds the 10 GiB cap")


def free_bytes(path: Path) -> int:
    space = os.statvfs(path)
    return space.f_bavail * space.f_frsize


def require_space(path: Path, incoming: int = 0) -> None:
    if free_bytes(path) < RESERVE + incoming:
        raise ValueError("Insufficient space to retain the 512 MiB free-space reserve")


def lock_directory(path: Path, filename: str = ".run.lock") -> int:
    fd = os.open(path / filename, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise ValueError("Beta data or operator directory is already in use") from exc
    return fd
