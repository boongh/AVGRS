"""Local, single-worker beta storage admission and upload accounting."""

from __future__ import annotations

import errno
import hashlib
import re
import secrets
import shutil
import stat
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Never

from avgrs.protocol.errors import ApiErrorCode
from avgrs.service.adapters import UploadStage, upload_stage
from avgrs.service.handlers import ServiceError

if TYPE_CHECKING:
    from .adapters import SqliteStateStore


@dataclass(frozen=True, slots=True)
class StorageLimits:
    data_bytes: int = 10 << 30
    actor_bytes: int = 1 << 30
    artifact_bytes: int = 25 << 20
    temp_bytes: int = 256 << 20
    reserve_bytes: int = 1 << 30


def full() -> Never:
    raise ServiceError(
        code=ApiErrorCode.RATE_LIMITED,
        message="Storage budget exhausted",
        status_code=507,
    )


def _size(path: Path) -> int:
    try:
        stat = path.stat()
        return max(stat.st_size, getattr(stat, "st_blocks", 0) * 512)
    except FileNotFoundError:
        return 0


def _blob_usage(root: Path) -> int:
    """Count allocated files once even when multiple names share an inode."""
    seen: set[tuple[int, int]] = set()
    total = 0
    for path in root.rglob("*"):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_nlink > 1:
            identity = (info.st_dev, info.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
        total += max(info.st_size, getattr(info, "st_blocks", 0) * 512)
    return total


class BetaStorage:
    """Use the SQLite store lock for both temporary reservations and publication.

    Scan the dedicated blob root once at startup. Live checks use counters and
    a fixed number of file stats, regardless of the number of stored artifacts.
    """

    def __init__(
        self, store: SqliteStateStore, root: str, limits: StorageLimits
    ) -> None:
        self.store = store
        self.root = Path(root)
        self.limits = limits
        self.db = Path(store._db_path)
        self.spool = Path(tempfile.gettempdir())
        self._pending: Counter[str] = Counter()
        self._temp = 0
        self._spooled = 0
        self._staging = self.root / ".avgrs-staging"
        if self._staging.is_symlink():
            raise ValueError("Beta staging must be a private directory")
        if self._staging.exists():
            with store.transaction(write=False):
                for folder in self._staging.iterdir():
                    if re.fullmatch("[0-9a-f]{32}", folder.name) and folder.is_dir(
                        follow_symlinks=False
                    ):
                        self._recover(folder)
            if not any(self._staging.iterdir()):
                self._staging.rmdir()
        self._blob_bytes = _blob_usage(self.root)
        store._db.executescript("""
            CREATE TABLE IF NOT EXISTS beta_uploads(
                actor TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL,
                PRIMARY KEY(actor,sha));
            PRAGMA wal_autocheckpoint=128;
            PRAGMA journal_size_limit=524288;
        """)
        self._page_size = store._db.execute("PRAGMA page_size").fetchone()[0]

    def _recover(self, folder: Path) -> None:
        """Reconcile only links proven to belong to this interrupted stage."""
        data = folder / "data"
        for manifest in folder.iterdir():
            if not re.fullmatch(r"[0-9a-f]{64}\.json", manifest.name):
                continue
            if not manifest.is_file(follow_symlinks=False):
                continue
            sha = manifest.stem
            dest = self.root / sha[:2] / sha
            if (
                not dest.parent.is_symlink()
                and self.store.get_blob_metadata(sha) is None
            ):
                for source, target in (
                    (data, dest),
                    (manifest, dest.with_suffix(".json")),
                ):
                    if (
                        source.is_file(follow_symlinks=False)
                        and target.is_file(follow_symlinks=False)
                        and source.samefile(target)
                    ):
                        target.unlink()
            # Drop the recovery evidence only after checking both links.
            manifest.unlink()
        if data.is_file(follow_symlinks=False):
            data.unlink()
        if not any(folder.iterdir()):
            folder.rmdir()

    @contextmanager
    def _stage(self) -> Iterator[UploadStage]:
        # Hard links require the same filesystem. Keep the private directory
        # alive past put_stream so even a crash immediately before SQL commit
        # leaves evidence for recovery.
        with self.store._lock:
            self._staging.mkdir(mode=0o700, exist_ok=True)
            folder = self._staging / secrets.token_hex(16)
            folder.mkdir(mode=0o700)
        stage = UploadStage(folder)
        token = upload_stage.set(stage)
        try:
            yield stage
        finally:
            upload_stage.reset(token)
            with self.store._lock:
                shutil.rmtree(folder)
                if not any(self._staging.iterdir()):
                    self._staging.rmdir()

    def _remaining(self) -> int:
        database = sum(
            _size(Path(str(self.db) + s)) for s in ("", "-wal", "-shm", "-journal")
        )
        free = min(shutil.disk_usage(path).free for path in (self.root, self.db.parent))
        # Leave room for the next WAL checkpoint and filesystem metadata.
        return (
            min(
                self.limits.data_bytes - database - self._blob_bytes,
                free - self.limits.reserve_bytes,
            )
            - self._temp
            - (1 << 20)
        )

    def check_write(self) -> None:
        with self.store._lock:
            if self._remaining() <= 0:
                full()

    def bound_database(self) -> None:
        """Set SQLite's allocation limit before a writer can spill to the WAL."""
        db = self.store._db
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        capacity = self._remaining() // (2 * self._page_size)
        limit = max(pages, self.db.stat().st_size // self._page_size + capacity)
        db.execute(f"PRAGMA max_page_count={limit}")

    def before_commit(self) -> None:
        """Include uncheckpointed database growth and its WAL copy."""
        pages = self.store._db.execute("PRAGMA page_count").fetchone()[0]
        growth = max(0, pages * self._page_size - self.db.stat().st_size)
        if self._remaining() < 2 * growth:
            full()

    @contextmanager
    def _publish(self, actor: str, sha: str, size: int) -> Iterator[None]:
        # Acquire the writer only after EOF. Keep idempotency, ownership and
        # blob metadata in the same transaction and unwind links on rollback.
        path = self.root / sha[:2] / sha
        metadata = path.with_suffix(".json")
        with self.store._lock:
            new_files = [p for p in (path, metadata) if not p.exists()]
            try:
                with self.store.transaction():
                    db = self.store._db
                    db.execute(
                        "INSERT OR IGNORE INTO beta_uploads VALUES(?,?,?)",
                        (actor, sha, size),
                    )
                    if self.store.beta_storage_usage(actor) > self.limits.actor_bytes:
                        full()
                    yield
                    extra = sum(_size(p) for p in new_files)
                    if self._remaining() < max(0, extra - size):
                        full()
            except BaseException:
                for p in new_files:
                    p.unlink(missing_ok=True)
                raise
            self._blob_bytes += extra

    @contextmanager
    def upload(
        self, actor: str, chunks: Iterable[bytes], *, keyed: bool, maximum: int
    ) -> Iterator[Iterator[bytes]]:
        """Reserve before writing each chunk, including the idempotency spool."""
        copies = 2 if keyed else 1
        size = 0
        digest = hashlib.sha256()
        with self.store._lock:
            used = self.store.beta_storage_usage(actor)

        def stream() -> Iterator[bytes]:
            nonlocal size
            for chunk in chunks:
                n = len(chunk)
                if size + n > maximum:
                    raise ServiceError(
                        code=ApiErrorCode.ARTIFACT_SIZE_EXCEEDED,
                        message="Upload exceeds size limit",
                    )
                with self.store._lock:
                    if (
                        self._temp + copies * n > self.limits.temp_bytes
                        or self._remaining() < copies * n
                    ):
                        full()
                    if keyed and shutil.disk_usage(self.spool).free < self._spooled + n:
                        full()
                    # At quota, allow an existing digest to be retried. Only an
                    # already charged blob can pass the final ownership check.
                    if (
                        used + self._pending[actor] + n > self.limits.actor_bytes
                        and size + n > used
                    ):
                        full()
                    self._temp += copies * n
                    self._spooled += n if keyed else 0
                    self._pending[actor] += n
                    size += n
                digest.update(chunk)
                yield chunk
            stack.enter_context(self._publish(actor, digest.hexdigest(), size))

        try:
            with self._stage() as stage, ExitStack() as stack:
                yield stream()
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                full()
            raise
        finally:
            with self.store._lock:
                self._temp -= copies * size
                self._spooled -= size if keyed else 0
                self._pending[actor] -= size
                if not self._pending[actor]:
                    del self._pending[actor]
        if stage.after_commit is not None:
            stage.after_commit()
