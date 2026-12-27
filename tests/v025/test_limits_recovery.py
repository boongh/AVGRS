"""Crash consistency of private beta upload publication."""

from __future__ import annotations

import hashlib
import multiprocessing
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from avgrs.service import LocalFsBlobStore, ServiceError, SqliteStateStore
from avgrs.service.beta_storage import BetaStorage, StorageLimits, full

PAYLOAD = b"interrupted publication"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
CRASH = 52


def storage_at(base: Path) -> BetaStorage:
    store = SqliteStateStore(str(base / "beta.db"))
    root = base / "blobs"
    root.mkdir(exist_ok=True)
    storage = BetaStorage(store, str(root), StorageLimits())
    store.beta_storage = storage
    return storage


def upload(storage: BetaStorage, phase: str) -> None:
    blobs = LocalFsBlobStore(str(storage.root))

    def chunks() -> Iterator[bytes]:
        yield PAYLOAD
        if phase == "streaming":
            os._exit(CRASH)

    with storage.upload("owner", chunks(), keyed=False, maximum=100) as stream:
        meta = blobs.put_stream(stream, media_type="text/plain")
        storage.store.register_blob_metadata(meta)
        if phase == "before_commit":
            os._exit(CRASH)


def crash_at(base: Path, phase: str) -> None:
    storage = storage_at(base)
    link = os.link

    def publish(src: Path, dest: Path) -> None:
        link(src, dest)
        if phase == "first_link":
            os._exit(CRASH)

    with patch("os.link", side_effect=publish):
        upload(storage, phase)


@pytest.mark.parametrize("phase", ["streaming", "first_link", "before_commit"])
def test_crash_cleanup(tmp_path: Path, phase: str) -> None:
    storage = storage_at(tmp_path)
    keep = storage.root / "tmp_unrelated"
    keep.mkdir()
    (keep / "data").write_bytes(b"unrelated")
    process = multiprocessing.get_context("spawn").Process(
        target=crash_at, args=(tmp_path, phase)
    )
    process.start()
    process.join(10)
    assert process.exitcode == CRASH
    restarted = storage_at(tmp_path)
    assert restarted.store.beta_storage_usage() == 0
    assert (keep / "data").read_bytes() == b"unrelated"
    assert [p for p in storage.root.rglob("*") if p.is_file()] == [keep / "data"]
    upload(restarted, "retry")
    assert restarted.store.beta_storage_usage() == len(PAYLOAD)


def test_committed_and_unrelated_links_survive(tmp_path: Path) -> None:
    storage = storage_at(tmp_path)
    upload(storage, "commit")
    path = storage.root / DIGEST[:2] / DIGEST
    # Recreate the instant after SQL commit but before stage cleanup.
    stage = storage.root / ".avgrs-staging" / ("1" * 32)
    stage.mkdir(parents=True)
    (stage / "data").hardlink_to(path)
    (stage / (DIGEST + ".json")).hardlink_to(path.with_suffix(".json"))
    unrelated = storage.root / "another-link"
    unrelated.hardlink_to(path)
    other = storage.root / "ab" / ("ab" * 32)
    other.parent.mkdir(exist_ok=True)
    other.write_bytes(b"unrelated")
    fake = stage.parent / ("2" * 32)
    fake.mkdir()
    (fake / "data").write_bytes(b"fake")
    (fake / (other.name + ".json")).write_bytes(b"fake")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_bytes(b"private")
    (stage.parent / ("3" * 32)).symlink_to(outside, target_is_directory=True)
    restarted = storage_at(tmp_path)
    assert path.read_bytes() == unrelated.read_bytes() == PAYLOAD
    assert path.with_suffix(".json").is_file()
    assert restarted.store.beta_storage_usage("owner") == len(PAYLOAD)
    assert other.read_bytes() == b"unrelated"
    assert (outside / "data").read_bytes() == b"private"
    assert not stage.exists()
    assert not fake.exists()
    assert restarted._blob_bytes == storage._blob_bytes + max(
        other.stat().st_size, getattr(other.stat(), "st_blocks", 0) * 512
    )


def test_notify_only_after_commit(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from avgrs.server.app import ServerConfig, create_app

    cfg = ServerConfig(
        beta=True,
        use_sqlite_auth=True,
        db_path=str(tmp_path / "beta.db"),
        blob_root=str(tmp_path / "blobs"),
        bootstrap_admin_token="a" * 32,
        assignment_secret=b"b" * 32,
    )
    service = create_app(config=cfg).state.service
    actor = service.auth_policy.authenticate("Bearer " + "a" * 32)
    store = service.auth_policy.store
    storage = store.beta_storage
    observed: list[bool] = []

    def record(event: object) -> None:
        observed.append(store._db.in_transaction)

    def send() -> None:
        with storage.upload("owner", [PAYLOAD], keyed=False, maximum=100) as stream:
            service.upload_artifact(actor, stream, media_type="text/plain")

    with patch.object(service.event_sink, "publish", side_effect=record):
        with (
            patch.object(storage, "before_commit", side_effect=full),
            pytest.raises(ServiceError) as caught,
        ):
            send()
        assert caught.value.status_code == 507
        assert store.beta_storage_usage() == 0
        assert observed == []
        send()
        assert observed == [False]
