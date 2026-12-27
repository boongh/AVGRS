"""Tests for offline operator safety and recovery."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from avgrs.service.adapters import BlobMetadata, encode

BETA = Path(__file__).resolve().parents[2] / "deploy/beta"
DB = "avgrs.sqlite3"


def _run(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BETA / "manage.py"), *args],
        env={"BETA_LOCAL_DIR": str(directory)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(os.getuid() == 0, reason="Beta operator commands require non-root")
def test_init_keeps_secrets_private_and_stable(tmp_path: Path) -> None:
    private = tmp_path / "private"
    command = _run(tmp_path, "init")
    assert command.returncode == 0, command.stderr
    before = {file.name: file.read_bytes() for file in private.iterdir()}
    assert set(before) == {"admin_token", "assignment_secret"}
    assert len(set(before.values())) == 2
    for name, value in before.items():
        assert len(value.strip()) >= 32 and value.isascii()
        assert (private / name).stat().st_mode & 0o777 == 0o600
        assert value.strip().decode() not in command.stdout + command.stderr
    assert _run(tmp_path, "init").returncode == 0
    assert before == {file.name: file.read_bytes() for file in private.iterdir()}
    up = _run(tmp_path, "up")
    assert up.returncode != 0 and "dedicated filesystem mount" in up.stderr


def test_snapshot_roundtrip_and_corrupt_restore(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir(mode=0o700)
    data = b"<html>inert artifact</html>"
    digest = hashlib.sha256(data).hexdigest()
    record = BlobMetadata(digest, "text/html", len(data), 1_700_000_000.0)
    tagged = encode(record)
    assert isinstance(tagged, list) and tagged[0] == "BlobMetadata"
    metadata = json.dumps(tagged[1])
    blob = live / "blobs" / digest[:2] / digest
    blob.parent.mkdir(parents=True)
    blob.write_bytes(data)
    blob.with_suffix(".json").write_text(metadata)
    (live / "assignment_secret").write_text("never copy arbitrary files")
    saved = tmp_path / "saved"
    recovered = tmp_path / "recovered"
    recovered.mkdir(mode=0o700)
    # Retain a committed WAL with an open connection to exercise SQLite's backup API.
    with closing(sqlite3.connect(live / DB)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE blobs (sha TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO blobs VALUES (?, ?)", (digest, json.dumps(tagged)))
        db.commit()
        run = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from pathlib import Path
import snapshot

live, saved, recovered = map(Path, sys.argv[1:])
snapshot.backup(live, saved)
snapshot.restore(saved, recovered)
""",
                str(live),
                str(saved),
                str(recovered),
            ],
            cwd=BETA,
            capture_output=True,
            text=True,
            check=False,
        )
    assert run.returncode == 0, run.stderr
    assert {p.name for p in saved.iterdir()} == {DB, "blobs"}
    restored = recovered / blob.relative_to(live)
    assert restored.read_bytes() == data
    with closing(sqlite3.connect(recovered / DB)) as db:
        assert db.execute("SELECT sha FROM blobs").fetchall() == [(digest,)]

    (saved / blob.relative_to(live)).write_bytes(b"x" * len(data))
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
import snapshot

snapshot.restore(Path(sys.argv[1]), Path(sys.argv[2]))
""",
            str(saved),
            str(empty),
        ],
        cwd=BETA,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode != 0 and "Artifact hash mismatch" in run.stderr
    assert not list(empty.iterdir())


def test_recover_participant_offline(tmp_path, monkeypatch):
    from avgrs.service import ServiceError, SqliteTokenAuthPolicy, SystemClock

    monkeypatch.syspath_prepend(str(BETA))
    import manage
    from storage import lock_directory

    private = tmp_path / "private"
    data = tmp_path / "data"
    data.mkdir()
    old_mask = os.umask(0o077)
    try:
        manage.initialize(private)
    finally:
        os.umask(old_mask)
    policy = SqliteTokenAuthPolicy(
        db_path=str(data / DB), beta=True, clock=SystemClock()
    )
    owner, _ = policy.bootstrap_admin(
        token=(private / "admin_token").read_text().strip()
    )
    code = policy.create_invite(
        created_by=owner,
        label="trial",
        roles=frozenset({"CONTRIBUTOR"}),
        expires_at=SystemClock().now() + 60,
    )
    _, original = policy.accept_invite(invite_code=code, username="Lee")
    with (
        os.fdopen(lock_directory(data), "rb"),
        pytest.raises(ValueError, match="already in use"),
    ):
        manage.recover_participant(private, data, "lee")
    with pytest.raises(ValueError, match="refused"):
        manage.recover_participant(private, data, "owner")
    assert not list(private.glob("*.pat"))
    path = manage.recover_participant(private, data, "lee")
    assert path.parent == private and path.stat().st_mode & 0o777 == 0o600
    assert policy.authenticate("Bearer " + path.read_text().strip()).actor_id == "lee"
    with pytest.raises(ServiceError):
        policy.authenticate("Bearer " + original)
