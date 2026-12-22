"""SQLite reputation cache and append-only ledger operations."""

from __future__ import annotations

import math
import sqlite3
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

from avgrs.core import GateType, NodeStage, ParentRepinnedEvent, StageAdvancedEvent

from .scheduling import ReputationConfig

if TYPE_CHECKING:
    from avgrs.core import ProjectedNode

    from .adapters import DisputeRecord, NodeView, StageAttestation


REPUTATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS actor_reputation(
  sponsor_actor_id TEXT PRIMARY KEY, rep REAL NOT NULL, epoch_gain REAL NOT NULL,
  epoch_id INTEGER NOT NULL, cooldown_until REAL NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rep_ledger(
  id INTEGER PRIMARY KEY, sponsor_actor_id TEXT NOT NULL, kind TEXT NOT NULL,
  node_id TEXT, tx_id TEXT, gate TEXT, attestation_id TEXT,
  delta REAL NOT NULL, actual_slashed REAL NOT NULL, settle_at REAL,
  ref_event_id INTEGER REFERENCES rep_ledger(id), created_at REAL NOT NULL,
  UNIQUE(kind,ref_event_id));
CREATE INDEX IF NOT EXISTS rep_ledger_tx ON rep_ledger(tx_id,kind);
CREATE INDEX IF NOT EXISTS rep_ledger_pending ON rep_ledger(kind,settle_at);
CREATE INDEX IF NOT EXISTS rep_ledger_actor ON rep_ledger(sponsor_actor_id,id);
CREATE TABLE IF NOT EXISTS actor_pair_stats(
  sponsor_a TEXT, sponsor_b TEXT, count INTEGER NOT NULL, window_ts INTEGER NOT NULL,
  PRIMARY KEY(sponsor_a,sponsor_b));
"""


class SqliteReputation:
    """Use the state store's connection and transaction for every ledger write."""

    _db: sqlite3.Connection
    reputation_config: ReputationConfig | None = None

    if TYPE_CHECKING:

        def transaction(
            self, *, write: bool = True
        ) -> AbstractContextManager[None]: ...

        def _node(self, node_id: str, now: float) -> NodeView: ...

        def _attestation_for_tx(self, tx_id: str) -> StageAttestation | None: ...

        def _open_reputation_dispute_targets(self, now: float) -> set[str]: ...

    def set_actor_reputation(
        self,
        sponsor_actor_id: str,
        *,
        rep: float,
        created_at: float,
        now: float,
    ) -> None:
        """Seed or adjust a sponsor's genesis balance and record the delta."""
        if not math.isfinite(rep) or rep < 0:
            raise ValueError("Reputation must be finite and non-negative")
        with self.transaction():
            prior = self.get_actor_reputation(sponsor_actor_id)
            cfg = self.reputation_config or ReputationConfig()
            epoch = math.floor(now / cfg.epoch_duration_sec)
            self._db.execute(
                "INSERT INTO actor_reputation VALUES(?,?,0,?,0,?,?) "
                "ON CONFLICT(sponsor_actor_id) DO UPDATE SET rep=excluded.rep, "
                "updated_at=excluded.updated_at",
                (sponsor_actor_id, rep, epoch, created_at, now),
            )
            if prior is None or prior != rep:
                self._ledger(sponsor_actor_id, "INIT", now, delta=rep - (prior or 0.0))

    def get_actor_reputation(self, sponsor_actor_id: str) -> float | None:
        with self.transaction(write=False):
            row = self._db.execute(
                "SELECT rep FROM actor_reputation WHERE sponsor_actor_id=?",
                (sponsor_actor_id,),
            ).fetchone()
            return row[0] if row else None

    def _ledger(
        self,
        sponsor: str,
        kind: str,
        now: float,
        *,
        node_id: str | None = None,
        tx_id: str | None = None,
        gate: GateType | None = None,
        attestation_id: str | None = None,
        delta: float = 0.0,
        actual_slashed: float = 0.0,
        settle_at: float | None = None,
        ref_event_id: int | None = None,
        apply: bool = False,
    ) -> None:
        self._db.execute(
            "INSERT INTO rep_ledger(sponsor_actor_id,kind,node_id,tx_id,gate,"
            "attestation_id,delta,actual_slashed,settle_at,ref_event_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                sponsor,
                kind,
                node_id,
                tx_id,
                gate,
                attestation_id,
                delta,
                actual_slashed,
                settle_at,
                ref_event_id,
                now,
            ),
        )
        if apply:
            self._db.execute(
                "UPDATE actor_reputation SET rep=rep+?,updated_at=? "
                "WHERE sponsor_actor_id=?",
                (delta - actual_slashed, now, sponsor),
            )

    def _reset_rep_epoch(self, now: float) -> None:
        cfg = self.reputation_config
        if cfg is None:
            return
        epoch = math.floor(now / cfg.epoch_duration_sec)
        self._db.execute(
            "UPDATE actor_reputation SET epoch_gain=0,epoch_id=?,updated_at=? "
            "WHERE epoch_id!=?",
            (epoch, now, epoch),
        )

    def settle_pending_reputation(self, *, now: float) -> int:
        with self.transaction():
            return self._settle_reputation(now)

    def _settle_reputation(
        self, now: float, *, excluded: set[str] | None = None
    ) -> int:
        cfg = self.reputation_config
        if cfg is None:
            return 0
        self._reset_rep_epoch(now)
        held = self._open_reputation_dispute_targets(now) | (excluded or set())
        pending = self._db.execute(
            """SELECT p.id,p.sponsor_actor_id,p.node_id,p.tx_id,p.gate,p.attestation_id,
                      p.delta FROM rep_ledger p
               WHERE p.kind='CREDIT_PENDING' AND p.settle_at<=?
               AND NOT EXISTS (SELECT 1 FROM rep_ledger s
                  WHERE s.kind='CREDIT_SETTLED' AND s.ref_event_id=p.id)
               ORDER BY p.settle_at,p.id""",
            (now,),
        ).fetchall()
        count = 0
        nodes: dict[str, ProjectedNode] = {}
        for event_id, sponsor, nid, tx, gate, attestation, target_delta in pending:
            if tx in held:
                continue
            if nid not in nodes:
                nodes[nid] = self._node(nid, now).projected
            if tx not in nodes[nid].active_tx_ids:
                continue
            (gain,) = self._db.execute(
                "SELECT epoch_gain FROM actor_reputation WHERE sponsor_actor_id=?",
                (sponsor,),
            ).fetchone()
            delta = min(target_delta, max(0.0, cfg.epoch_gain_cap - gain))
            self._ledger(
                sponsor,
                "CREDIT_SETTLED",
                now,
                node_id=nid,
                tx_id=tx,
                gate=gate,
                attestation_id=attestation,
                delta=delta,
                ref_event_id=event_id,
                apply=True,
            )
            self._db.execute(
                "UPDATE actor_reputation SET epoch_gain=epoch_gain+? "
                "WHERE sponsor_actor_id=?",
                (delta, sponsor),
            )
            count += 1
        return count

    def _credit_pending(
        self,
        sponsor: str,
        creator: str,
        tx_id: str,
        att: StageAttestation,
        now: float,
    ) -> None:
        cfg = self.reputation_config
        if cfg is None or self.get_actor_reputation(sponsor) is None:
            return
        epoch = math.floor(now / cfg.epoch_duration_sec)
        a, b = sorted((sponsor, creator))
        (pair_count,) = self._db.execute(
            """INSERT INTO actor_pair_stats VALUES(?,?,1,?)
               ON CONFLICT(sponsor_a,sponsor_b) DO UPDATE SET
                 count=CASE WHEN window_ts=excluded.window_ts THEN count+1 ELSE 1 END,
                 window_ts=excluded.window_ts RETURNING count""",
            (a, b, epoch),
        ).fetchone()
        self._ledger(
            sponsor,
            "CREDIT_PENDING",
            now,
            node_id=att.node_id,
            tx_id=tx_id,
            gate=att.gate,
            attestation_id=att.attestation_id,
            delta=cfg.base_rep_gain / pair_count,
            settle_at=now + cfg.settle_window_sec,
        )

    def _slash(
        self,
        sponsor: str,
        kind: str,
        amount: float,
        now: float,
        *,
        node_id: str,
        tx_id: str | None = None,
        gate: GateType | None = None,
        attestation_id: str | None = None,
    ) -> None:
        rep = self.get_actor_reputation(sponsor)
        if rep is None:
            return
        self._ledger(
            sponsor,
            kind,
            now,
            node_id=node_id,
            tx_id=tx_id,
            gate=gate,
            attestation_id=attestation_id,
            actual_slashed=min(rep, amount),
            apply=True,
        )

    def _reputation_overturn(
        self,
        before: ProjectedNode,
        after: ProjectedNode,
        now: float,
    ) -> None:
        cfg = self.reputation_config
        if cfg is None:
            return
        removed = before.active_tx_ids - after.active_tx_ids
        restored = after.active_tx_ids - before.active_tx_ids
        if removed:
            self._settle_reputation(now, excluded=set(removed))
        for event in before.active_chain:
            if event.tx_id not in removed or not (
                isinstance(event, ParentRepinnedEvent)
                or isinstance(event, StageAdvancedEvent)
                and event.to_stage
                in {
                    NodeStage.ACCEPTED,
                    NodeStage.VERIFIED,
                }
            ):
                continue
            att = self._attestation_for_tx(event.tx_id)
            if att is None:
                continue
            sponsor = att.sponsor_actor_id or att.actor_id
            rep = self.get_actor_reputation(sponsor)
            if rep is None:
                continue
            unrestored = self._db.execute(
                """SELECT 1 FROM rep_ledger s
                   WHERE kind='SLASH' AND tx_id=? AND attestation_id=?
                   AND NOT EXISTS (SELECT 1 FROM rep_ledger r
                     WHERE r.kind='RESTORE' AND r.ref_event_id=s.id)""",
                (event.tx_id, att.attestation_id),
            ).fetchone()
            if unrestored:
                continue
            ratio = (
                cfg.semantic_slash_lambda
                if event.gate == GateType.SEMANTIC
                else cfg.acceptance_slash_lambda
            )
            self._slash(
                sponsor,
                "SLASH",
                max(cfg.min_slash, ratio * rep),
                now,
                node_id=before.node_id,
                tx_id=event.tx_id,
                gate=event.gate,
                attestation_id=att.attestation_id,
            )
        for tx_id in sorted(restored):
            rows = self._db.execute(
                """SELECT id,sponsor_actor_id,gate,attestation_id,actual_slashed
                   FROM rep_ledger s WHERE s.kind='SLASH' AND s.tx_id=?
                   AND NOT EXISTS (SELECT 1 FROM rep_ledger r
                     WHERE r.kind='RESTORE' AND r.ref_event_id=s.id)""",
                (tx_id,),
            ).fetchall()
            for event_id, sponsor, gate, attestation, amount in rows:
                self._ledger(
                    sponsor,
                    "RESTORE",
                    now,
                    node_id=before.node_id,
                    tx_id=tx_id,
                    gate=gate,
                    attestation_id=attestation,
                    delta=amount,
                    ref_event_id=event_id,
                    apply=True,
                )

    def _reputation_dismiss(
        self,
        dispute: DisputeRecord,
        att: StageAttestation | None,
        now: float,
    ) -> None:
        cfg = self.reputation_config
        if cfg is not None and att is not None and att.payload.get("frivolous") is True:
            self._settle_reputation(now, excluded={dispute.target_tx_id})
            self._slash(
                dispute.opened_by,
                "FRIVOLOUS_DISPUTE_SLASH",
                cfg.frivolous_dispute_slash,
                now,
                node_id=dispute.node_id,
                tx_id=dispute.target_tx_id,
                gate=GateType.DISPUTE,
                attestation_id=att.attestation_id,
            )
