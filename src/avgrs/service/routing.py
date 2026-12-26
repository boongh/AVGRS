"""Sponsor-scoped worker profiles and short-lived work discovery tickets."""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from avgrs.protocol.schemas import WorkKind

if TYPE_CHECKING:
    from .adapters import DirectionRecord

ROUTING_SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_checkins(
    sponsor TEXT PRIMARY KEY, runners TEXT, tags TEXT, slots INTEGER, expires REAL);
CREATE TABLE IF NOT EXISTS work_offers(
    sponsor TEXT, kind TEXT, direction TEXT, policy TEXT, expires REAL, offers TEXT,
    PRIMARY KEY(sponsor, kind, direction));
CREATE TABLE IF NOT EXISTS assignment_secret(
    id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB);
INSERT OR IGNORE INTO assignment_secret VALUES(1,randomblob(32));
"""


class Directory:
    """All operations run inside the caller's claim or check-in transaction."""

    def __init__(self, db: sqlite3.Connection, now: float) -> None:
        self.db = db
        self.now = now

    def checkin(
        self,
        sponsor: str,
        runners: Sequence[str],
        tags: Sequence[str],
        slots: int,
        ttl: float,
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO worker_checkins VALUES(?,?,?,?,?)",
            (sponsor, json.dumps(runners), json.dumps(tags), slots, self.now + ttl),
        )

    def eligible(
        self,
        direction: DirectionRecord,
        kind: WorkKind,
        profiles: Mapping[str, frozenset[str]],
    ) -> set[str] | None:
        config = direction.config
        required = set(config.capability_tags)
        if not (required or config.require_worker_checkin):
            return None
        allowed = (
            set()
            if config.require_worker_checkin
            else {sponsor for sponsor, tags in profiles.items() if required <= tags}
        )
        for sponsor, runners, tags, slots in self.db.execute(
            "SELECT sponsor,runners,tags,slots FROM worker_checkins WHERE expires>?",
            (self.now,),
        ):
            if config.require_worker_checkin and (
                slots <= 0
                or (
                    kind == WorkKind.EVIDENCE_RUN
                    and direction.execution_profile.runner_type
                    not in json.loads(runners)
                )
            ):
                continue
            if required <= (set(json.loads(tags)) | profiles.get(sponsor, frozenset())):
                allowed.add(sponsor)
        return allowed

    def offers(
        self,
        sponsor: str,
        direction: DirectionRecord,
        kind: WorkKind,
        policy: str,
        heads: Mapping[str, str],
        *,
        issue: bool,
    ) -> dict[str, str]:
        """Keep even exhausted hands until expiry. Bind each ticket to a stage."""
        key = (sponsor, kind, direction.direction_id)
        row = self.db.execute(
            "SELECT offers FROM work_offers WHERE sponsor=? AND kind=? "
            "AND direction=? AND policy=? AND expires>?",
            (*key, policy, self.now),
        ).fetchone()
        offered = json.loads(row[0]) if row else {}
        if issue and (not row or policy == "OPEN_PICK"):
            items = list(heads)
            if policy == "DEALT_HAND":
                secrets.SystemRandom().shuffle(items)
                items = items[: direction.config.dealt_hand_size]
            updated = {}
            for item in items:
                prior = offered.get(item)
                token = (
                    prior[1]
                    if prior and prior[0] == heads[item]
                    else secrets.token_hex(16)
                )
                updated[item] = [heads[item], token]
            offered = updated
            self.db.execute(
                "INSERT OR REPLACE INTO work_offers VALUES(?,?,?,?,?,?)",
                (
                    *key,
                    policy,
                    self.now + direction.config.dealt_hand_ttl_sec,
                    json.dumps(offered),
                ),
            )
        return {
            item: token
            for item, (head, token) in offered.items()
            if heads.get(item) == head
        }
