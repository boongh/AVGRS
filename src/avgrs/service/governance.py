"""SQLite account governance metadata, independent of research event history."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from avgrs.service.adapters import SqliteStateStore


def migrate_invites(db: sqlite3.Connection) -> None:
    """Preserve legacy secrets and leave unknown creation times null."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(invites)")}
    for name, kind in (
        ("created_by", "TEXT"),
        ("used_by_actor_id", "TEXT"),
        ("invite_id", "TEXT"),
        ("created_at", "REAL"),
        ("revoked_at", "REAL"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE invites ADD COLUMN {name} {kind}")
    db.execute(
        "UPDATE invites SET invite_id=lower(hex(randomblob(16))) "
        "WHERE invite_id IS NULL"
    )
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS invites_by_id ON invites(invite_id)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS admin_actions(
            actor_id TEXT NOT NULL, operation TEXT NOT NULL, target TEXT NOT NULL,
            result TEXT NOT NULL, timestamp REAL NOT NULL)"""
    )


def storage_bytes(store: SqliteStateStore, actor_id: str | None = None) -> int:
    usage = getattr(store, "beta_storage_usage", None)
    return int(usage(actor_id)) if callable(usage) else 0


def record_action(
    db: sqlite3.Connection,
    actor_id: str,
    operation: str,
    target: str,
    now: float,
    result: str = "success",
) -> None:
    """Only pass validated identifiers. Never record labels, request data or errors."""
    db.execute(
        "INSERT INTO admin_actions VALUES(?,?,?,?,?)",
        (actor_id, operation, target, result, now),
    )


@contextmanager
def admin_write(
    store: SqliteStateStore, actor_id: str, operation: str, target: str, now: float
) -> Iterator[None]:
    """Commit audit and mutation together. Discard unverified targets on failure."""
    from .handlers import ServiceError

    try:
        with store.transaction():
            yield
            record_action(store._db, actor_id, operation, target, now)
    except ServiceError as exc:
        with store.transaction():
            record_action(
                store._db,
                actor_id,
                operation,
                "unknown" if exc.status_code == 404 else target,
                now,
                exc.code.value,
            )
        raise


def user_counts(db: sqlite3.Connection) -> dict[str, int]:
    total, active = db.execute(
        "SELECT count(*),count(*) FILTER (WHERE disabled_at IS NULL) FROM users"
    ).fetchone()
    return {
        "total_users": total,
        "active_users": active,
        "disabled_users": total - active,
    }


def overview(store: SqliteStateStore, now: float, version: str) -> dict[str, object]:
    db = store._db
    pending = db.execute(
        "SELECT count(*) FROM invites WHERE used_at IS NULL AND revoked_at IS NULL "
        "AND expires_at>?",
        (now,),
    ).fetchone()[0]
    active = db.execute(
        "SELECT count(*) FROM leases WHERE completed=0 AND invalidated IS NULL "
        "AND until>?",
        (now,),
    ).fetchone()[0]
    actions = [
        {
            "actor_id": actor_id,
            "operation": op,
            "target": target,
            "result": result,
            "timestamp": timestamp,
        }
        for actor_id, op, target, result, timestamp in db.execute(
            "SELECT actor_id,operation,target,result,timestamp FROM admin_actions "
            "ORDER BY rowid DESC LIMIT 20"
        )
    ]
    warnings: list[str] = []
    if db.execute(
        "SELECT 1 FROM api_tokens JOIN users USING(actor_id) "
        "WHERE expires_at IS NULL AND revoked_at IS NULL AND disabled_at IS NULL "
        "AND token_id!='bootstrap' LIMIT 1"
    ).fetchone():
        warnings.append("Non-expiring personal access tokens are active.")
    if not callable(getattr(store, "beta_storage_usage", None)):
        warnings.append("Storage usage is unavailable.")
    return {
        **user_counts(db),
        "active_leases": active,
        "pending_invites": pending,
        "storage_bytes": storage_bytes(store),
        "server_version": version,
        "warnings": warnings,
        "recent_actions": actions,
    }
