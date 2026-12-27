"""Load private bootstrap files and guard the capped mount before exec."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from storage import check_capacity, lock_directory


def read_secret(path: Path) -> str:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError(f"{path.name} must be an operator-owned private file")
    raw = path.read_bytes().removesuffix(b"\n")
    if len(raw) < 32 or any(byte < 33 or byte > 126 for byte in raw):
        raise ValueError(
            f"{path.name} must contain at least 32 printable ASCII characters"
        )
    return raw.decode("ascii")


def main() -> None:
    try:
        if os.getuid() == 0 or os.getgid() == 0:
            raise ValueError("Beta API must run as a non-root user and group")
        os.umask(0o077)
        check_capacity(Path("/data"))
        lock = lock_directory(Path("/data"))
        os.set_inheritable(lock, True)
        os.environ["AVGRS_ADMIN_TOKEN"] = read_secret(Path("/run/secrets/admin_token"))
        os.environ["AVGRS_ASSIGNMENT_SECRET"] = read_secret(
            Path("/run/secrets/assignment_secret")
        )
        os.execvp(sys.argv[1], sys.argv[1:])
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
