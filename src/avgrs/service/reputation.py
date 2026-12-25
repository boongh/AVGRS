"""SQLite reputation cache and append-only ledger operations."""

from __future__ import annotations

import math
import sqlite3
from contextlib import AbstractContextManager
from dataclasses import asdict
from typing import TYPE_CHECKING

from avgrs.core import GateType, NodeRejectedEvent, NodeStage, StageAdvancedEvent
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import MAX_PAGE_LIMIT

from .scheduling import AssignmentSchedulerConfig, ReputationConfig

if TYPE_CHECKING:
    from avgrs.core.types import NodeEvent, ProjectedNode

    from .adapters import DirectionRecord, DisputeRecord, NodeView, StageAttestation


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
  cause_tx_id TEXT, UNIQUE(kind,ref_event_id));
CREATE TABLE IF NOT EXISTS rollback_exclusions(
  node TEXT, tx TEXT, sponsor TEXT, PRIMARY KEY(node,tx,sponsor));
CREATE TABLE IF NOT EXISTS dispute_policy(
  id TEXT PRIMARY KEY, sponsor TEXT, node TEXT, target TEXT, bond REAL,
  decision TEXT, resolved REAL);
CREATE INDEX IF NOT EXISTS dispute_history ON dispute_policy(sponsor,resolved);
CREATE INDEX IF NOT EXISTS rep_ledger_att ON rep_ledger(attestation_id,kind);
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
    scheduler_config: AssignmentSchedulerConfig | None = None

    if TYPE_CHECKING:

        def transaction(
            self, *, write: bool = True
        ) -> AbstractContextManager[None]: ...

        def _direction(self, id_: str) -> DirectionRecord: ...

        def _node(self, node_id: str, now: float) -> NodeView: ...

        def _attestations_for_tx(
            self, node_id: str, tx_id: str
        ) -> tuple[StageAttestation, ...]: ...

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
        cause_tx_id: str | None = None,
    ) -> None:
        self._db.execute(
            "INSERT INTO rep_ledger(sponsor_actor_id,kind,node_id,tx_id,gate,"
            "attestation_id,delta,actual_slashed,settle_at,ref_event_id,"
            "created_at,cause_tx_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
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
                cause_tx_id,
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
        held = self._open_reputation_dispute_targets(now)
        pending = self._db.execute("""
          SELECT id,sponsor_actor_id,node_id,tx_id,gate,attestation_id,
            delta,kind,settle_at,cause_tx_id
          FROM rep_ledger p WHERE kind IN ('CREDIT_PENDING','BOUNTY_PENDING')
          AND NOT EXISTS (SELECT 1 FROM rep_ledger s WHERE s.ref_event_id=p.id)
          ORDER BY settle_at,id""").fetchall()
        count = 0
        nodes = {}
        for eid, sponsor, nid, tx, gate, att, delta, kind, due, target in pending:
            bounty = kind == "BOUNTY_PENDING"
            if nid not in nodes:
                nodes[nid] = self._node(nid, now).projected
            node = nodes[nid]
            if bounty:
                if target in node.active_tx_ids:
                    continue
            else:
                if tx not in node.active_tx_ids:
                    # Preserve the original due date while a counter-appeal can
                    # still restore the work. Forward progress seals the redo stack.
                    if not any(e.tx_id == tx for e in node.redo_stack):
                        self._void_pending(eid, now)
                    continue
                if (
                    gate in (GateType.SEMANTIC, GateType.EVIDENCE)
                    and self._direction(node.direction_id).config.credit_settlement_mode
                    == "ON_TERMINAL"
                ):
                    if node.effective_stage == NodeStage.EXPIRED:
                        self._void_pending(eid, now)
                        continue
                    if node.effective_stage not in (
                        NodeStage.ACCEPTED,
                        NodeStage.REJECTED,
                    ):
                        continue
                    terminal = next(
                        e
                        for e in node.active_chain
                        if isinstance(e, NodeRejectedEvent)
                        or isinstance(e, StageAdvancedEvent)
                        and e.to_stage == NodeStage.ACCEPTED
                    )
                    due = terminal.timestamp + cfg.settle_window_sec
            if (
                now < due
                or tx in (excluded or ())
                or (tx in held and now < due + cfg.max_settlement_hold_sec)
            ):
                continue
            self._ledger(
                sponsor,
                "BOUNTY_SETTLED" if bounty else "CREDIT_SETTLED",
                now,
                node_id=nid,
                tx_id=tx,
                gate=gate,
                attestation_id=att,
                delta=delta,
                ref_event_id=eid,
                cause_tx_id=target,
                apply=True,
            )
            count += 1
        return count

    def _reserve_gain(self, sponsor: str, amount: float, now: float) -> float:
        self._reset_rep_epoch(now)
        row = self._db.execute(
            "SELECT epoch_gain FROM actor_reputation WHERE sponsor_actor_id=?",
            (sponsor,),
        ).fetchone()
        if not row:
            return 0
        delta = min(amount, max(0, self.reputation_config.epoch_gain_cap - row[0]))
        self._db.execute(
            "UPDATE actor_reputation SET epoch_gain=epoch_gain+? WHERE "
            "sponsor_actor_id=?",
            (delta, sponsor),
        )
        return delta

    def _void_pending(self, eid: int, now: float, cause: str | None = None) -> None:
        row = self._db.execute(
            """SELECT sponsor_actor_id,node_id,tx_id,gate,
              attestation_id,delta,created_at,kind,cause_tx_id
            FROM rep_ledger p WHERE id=? AND NOT EXISTS(SELECT 1 FROM
              rep_ledger s WHERE s.ref_event_id=p.id)""",
            (eid,),
        ).fetchone()
        if not row:
            return
        sponsor, nid, tx, gate, att, delta, earned, kind, target = row
        self._ledger(
            sponsor,
            kind.replace("PENDING", "VOIDED"),
            now,
            node_id=nid,
            tx_id=tx,
            gate=gate,
            attestation_id=att,
            ref_event_id=eid,
            cause_tx_id=target or cause,
        )
        self._db.execute(
            "UPDATE actor_reputation SET epoch_gain=max(0,epoch_gain-?) "
            "WHERE sponsor_actor_id=? AND epoch_id=?",
            (
                delta,
                sponsor,
                math.floor(earned / self.reputation_config.epoch_duration_sec),
            ),
        )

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
        if att.gate == GateType.EVIDENCE and sponsor == creator:
            return
        amount = (
            cfg.evidence_rep_gain
            if att.gate == GateType.EVIDENCE
            else cfg.base_rep_gain
        )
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
            delta=self._reserve_gain(sponsor, amount / pair_count, now),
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

    def _signers(self, nid: str, event: NodeEvent) -> tuple[StageAttestation, ...]:
        votes = self._attestations_for_tx(nid, event.tx_id)
        if isinstance(event, NodeRejectedEvent) and event.gate == GateType.DISPUTE:
            # A kill's rejection and void share the arbiter's receipt.
            void = self._db.execute(
                "SELECT tx FROM events WHERE node=? AND seq=?", (nid, event.seq - 1)
            ).fetchone()
            return self._attestations_for_tx(nid, void[0])
        if getattr(event, "gate", None) == GateType.ACCEPTANCE:
            verdict = "FAIL" if isinstance(event, NodeRejectedEvent) else "PASS"
            return tuple(a for a in votes if a.payload["verdict"] == verdict)
        return votes

    def _fault(
        self,
        att: StageAttestation,
        tx: str,
        cause: str,
        now: float,
        *,
        confirmed: bool,
        void_pending: bool = True,
    ) -> float:
        cfg = self.reputation_config
        sponsor = att.sponsor_actor_id or att.actor_id
        rep = self.get_actor_reputation(sponsor)
        if cfg is None or rep is None:
            return 0
        key = dict(
            node_id=att.node_id,
            tx_id=tx,
            gate=att.gate,
            attestation_id=att.attestation_id,
            cause_tx_id=cause,
        )
        for (eid,) in self._db.execute(
            "SELECT id FROM rep_ledger WHERE kind='CREDIT_PENDING' AND "
            "attestation_id=?",
            (att.attestation_id,),
        ).fetchall():
            if void_pending:
                self._void_pending(eid, now, cause)
        if (
            not confirmed
            or self._db.execute(
                """SELECT 1 FROM rep_ledger s WHERE kind='SLASH' AND attestation_id=?
            AND NOT EXISTS(SELECT 1 FROM rep_ledger r WHERE
              r.ref_event_id=s.id AND r.kind='RESTORE')""",
                (att.attestation_id,),
            ).fetchone()
        ):
            return 0
        settled = self._db.execute(
            "SELECT delta FROM rep_ledger WHERE kind='CREDIT_SETTLED' AND "
            "attestation_id=?",
            (att.attestation_id,),
        ).fetchone()
        if settled:
            amount = min(rep, settled[0])
            self._ledger(
                sponsor,
                "CREDIT_CLAWBACK",
                now,
                actual_slashed=amount,
                apply=True,
                **key,
            )
            rep -= amount
        ratio = {
            GateType.SEMANTIC: cfg.semantic_slash_lambda,
            GateType.EVIDENCE: cfg.evidence_slash_lambda,
        }.get(att.gate, cfg.acceptance_slash_lambda)
        loss = min(rep, max(cfg.min_slash, ratio * rep))
        self._ledger(sponsor, "SLASH", now, actual_slashed=loss, apply=True, **key)
        return loss

    def _reward_transition(self, view: NodeView, event: NodeEvent, now: float) -> None:
        if self.reputation_config is None:
            return
        nid = view.projected.node_id
        winners = self._signers(nid, event)
        if isinstance(event, NodeRejectedEvent) and event.gate == GateType.ACCEPTANCE:
            # Only the intersection of faulted receipts counts.
            faults = None
            for vote in winners:
                scope = vote.payload.get("rejection_scope", "EMPIRICAL_FAILURE")
                selected = set()
                if scope in ("HYPOTHESIS_INVALID", "HYPOTHESIS_AND_EVIDENCE_INVALID"):
                    selected.add((GateType.SEMANTIC, 0))
                if scope in ("EVIDENCE_INVALID", "HYPOTHESIS_AND_EVIDENCE_INVALID"):
                    indices = vote.payload.get(
                        "fault_attestation_indices",
                        range(len(view.evidence_attestations)),
                    )
                    selected.update((GateType.EVIDENCE, i) for i in indices)
                faults = selected if faults is None else faults & selected
            for stage in view.projected.active_chain:
                if isinstance(stage, StageAdvancedEvent):
                    for i, att in enumerate(
                        self._attestations_for_tx(nid, stage.tx_id)
                    ):
                        if (stage.gate, i) in (faults or ()):
                            self._fault(
                                att,
                                stage.tx_id,
                                event.tx_id,
                                now,
                                confirmed=len(winners) >= 2,
                            )
        for att in winners:
            self._credit_pending(
                att.sponsor_actor_id or att.actor_id,
                view.created_by,
                event.tx_id,
                att,
                now,
            )

    def _cancel_bounties(self, node: ProjectedNode, now: float) -> None:
        rows = self._db.execute(
            """SELECT p.id,p.sponsor_actor_id,p.tx_id,p.cause_tx_id,s.delta
            FROM rep_ledger p LEFT JOIN rep_ledger s ON
              s.ref_event_id=p.id AND s.kind='BOUNTY_SETTLED'
            WHERE p.node_id=? AND p.kind='BOUNTY_PENDING' AND NOT EXISTS (
            SELECT 1 FROM rep_ledger t WHERE t.ref_event_id=p.id AND
              t.kind IN ('BOUNTY_VOIDED','BOUNTY_CLAWBACK'))""",
            (node.node_id,),
        ).fetchall()
        for eid, sponsor, tx, target, paid in rows:
            if target not in node.active_tx_ids:
                continue
            if paid is None:
                self._void_pending(eid, now)
            else:
                self._ledger(
                    sponsor,
                    "BOUNTY_CLAWBACK",
                    now,
                    node_id=node.node_id,
                    tx_id=tx,
                    cause_tx_id=target,
                    ref_event_id=eid,
                    actual_slashed=min(paid, self.get_actor_reputation(sponsor)),
                    apply=True,
                )

    def _reputation_overturn(
        self,
        before: ProjectedNode,
        after: ProjectedNode,
        now: float,
        dispute: DisputeRecord,
        void_tx: str,
        *,
        rollback: bool,
    ) -> None:
        cfg = self.reputation_config
        removed = before.active_tx_ids - after.active_tx_ids
        restored = after.active_tx_ids - before.active_tx_ids
        nid = before.node_id
        self._settle_reputation(now, excluded=set(removed))
        self._db.executemany(
            "DELETE FROM rollback_exclusions WHERE node=? AND tx=?",
            ((nid, tx) for tx in restored),
        )
        rows = self._db.execute(
            """SELECT id,sponsor_actor_id,tx_id,gate,attestation_id,
              actual_slashed,cause_tx_id FROM rep_ledger s
          WHERE node_id=? AND kind IN ('SLASH','CREDIT_CLAWBACK') AND NOT EXISTS (
          SELECT 1 FROM rep_ledger r WHERE r.kind='RESTORE' AND
            r.ref_event_id=s.id) ORDER BY id""",
            (nid,),
        ).fetchall()
        for eid, sponsor, tx, gate, att, amount, cause in rows:
            if tx in restored or cause in removed:
                self._ledger(
                    sponsor,
                    "RESTORE",
                    now,
                    node_id=nid,
                    tx_id=tx,
                    gate=gate,
                    attestation_id=att,
                    delta=amount,
                    ref_event_id=eid,
                    apply=True,
                )
        self._cancel_bounties(after, now)
        slashed = 0
        for event in before.active_chain:
            if event.tx_id not in removed:
                continue
            for att in self._signers(nid, event):
                sponsor = att.sponsor_actor_id or att.actor_id
                self._db.execute(
                    "INSERT OR IGNORE INTO rollback_exclusions VALUES(?,?,?)",
                    (nid, event.tx_id, sponsor),
                )
                slashed += self._fault(
                    att, event.tx_id, void_tx, now, confirmed=True, void_pending=False
                )
                if cfg and rollback:
                    self._db.execute(
                        "UPDATE actor_reputation SET "
                        "cooldown_until=max(cooldown_until,?) WHERE sponsor_actor_id=?",
                        (now + cfg.rollback_slash_cooldown_sec, sponsor),
                    )
        if cfg and slashed and cfg.bounty_fraction:
            delta = self._reserve_gain(
                dispute.opened_by, slashed * cfg.bounty_fraction, now
            )
            if delta:
                self._ledger(
                    dispute.opened_by,
                    "BOUNTY_PENDING",
                    now,
                    node_id=nid,
                    tx_id=void_tx,
                    cause_tx_id=dispute.target_tx_id,
                    delta=delta,
                    settle_at=now + cfg.settle_window_sec,
                )

    def _resolve_dispute_policy(
        self, dispute: DisputeRecord, att: StageAttestation, now: float
    ) -> None:
        decision = att.payload.get("dismissal_kind", att.payload["verdict"])
        self._db.execute(
            "UPDATE dispute_policy SET decision=?,resolved=? WHERE id=?",
            (decision, now, dispute.dispute_id),
        )
        cfg = self.reputation_config
        if cfg and decision == "FRIVOLOUS":
            self._settle_reputation(now, excluded={dispute.target_tx_id})
            rep = self.get_actor_reputation(dispute.opened_by) or 0
            self._slash(
                dispute.opened_by,
                "FRIVOLOUS_DISPUTE_SLASH",
                max(cfg.min_slash, cfg.frivolous_lambda * rep, cfg.dispute_bond_rep),
                now,
                node_id=dispute.node_id,
                tx_id=dispute.target_tx_id,
                gate=GateType.DISPUTE,
                attestation_id=att.attestation_id,
            )

    def _locked_rep(self, now: float) -> dict[str, float]:
        return dict(
            self._db.execute(
                """SELECT p.sponsor,sum(p.bond) FROM dispute_policy p
            JOIN disputes d ON p.id=d.id JOIN nodes n ON n.id=d.node
            WHERE d.status='OPEN' AND d.expires>? AND (n.deadline IS
              NULL OR n.deadline>?)
            GROUP BY p.sponsor""",
                (now, now),
            )
        )

    def get_actor_reputation_summary(
        self, sponsor_actor_id: str, *, now: float
    ) -> dict[str, object]:
        """Return safe, non-oracle self-reputation summary for one sponsor."""
        with self.transaction(write=False):
            row = self._db.execute(
                "SELECT rep,epoch_gain,epoch_id,cooldown_until "
                "FROM actor_reputation WHERE sponsor_actor_id=?",
                (sponsor_actor_id,),
            ).fetchone()
            if row is None:
                return {
                    "sponsor_actor_id": sponsor_actor_id,
                    "rep": None,
                    "available_rep": None,
                    "locked_rep": None,
                    "epoch_gain": None,
                    "epoch_gain_cap": None,
                    "cooldown_until": None,
                }
            rep_val = float(row[0])
            row_epoch_gain = float(row[1])
            row_epoch_id = int(row[2])
            row_cooldown = float(row[3])
            locked = float(self._locked_rep(now).get(sponsor_actor_id, 0.0))
            available = max(0.0, rep_val - locked)
            cfg = self.reputation_config
            if cfg is not None:
                current_epoch = math.floor(now / cfg.epoch_duration_sec)
                epoch_gain = row_epoch_gain if row_epoch_id == current_epoch else 0.0
                epoch_gain_cap: float | None = float(cfg.epoch_gain_cap)
            else:
                epoch_gain = row_epoch_gain
                epoch_gain_cap = None
            cooldown_until = row_cooldown if row_cooldown > now else None
            return {
                "sponsor_actor_id": sponsor_actor_id,
                "rep": rep_val,
                "available_rep": available,
                "locked_rep": locked,
                "epoch_gain": epoch_gain,
                "epoch_gain_cap": epoch_gain_cap,
                "cooldown_until": cooldown_until,
            }

    def list_admin_reputation(self, *, now: float) -> dict[str, object]:
        """Return admin reputation overview, configs, and per-sponsor balances."""
        with self.transaction(write=False):
            cfg = self.reputation_config
            sched_cfg = self.scheduler_config
            current_epoch = (
                math.floor(now / cfg.epoch_duration_sec) if cfg is not None else None
            )
            locked = self._locked_rep(now)
            window_sec = (cfg or ReputationConfig()).dismissal_window_sec
            streaks: dict[str, int] = {}
            streak_broken: set[str] = set()
            for sponsor, decision in self._db.execute(
                "SELECT sponsor,decision FROM dispute_policy "
                "WHERE resolved IS NOT NULL AND resolved>? "
                "ORDER BY resolved DESC, rowid DESC",
                (now - window_sec,),
            ):
                if sponsor in streak_broken:
                    continue
                if decision in ("UPHOLD_ROLLBACK", "UPHOLD_KILL"):
                    streak_broken.add(sponsor)
                else:
                    streaks[sponsor] = streaks.get(sponsor, 0) + 1
            rows = self._db.execute(
                "SELECT sponsor_actor_id,rep,epoch_gain,epoch_id,cooldown_until,"
                "created_at,updated_at FROM actor_reputation "
                "ORDER BY rep DESC, sponsor_actor_id ASC"
            ).fetchall()
            sponsors = []
            for (
                sponsor_id,
                rep_val,
                row_epoch_gain,
                row_epoch_id,
                row_cooldown,
                created_at,
                updated_at,
            ) in rows:
                rep_f = float(rep_val)
                locked_f = float(locked.get(sponsor_id, 0.0))
                available_f = max(0.0, rep_f - locked_f)
                if current_epoch is not None:
                    epoch_gain = (
                        float(row_epoch_gain)
                        if int(row_epoch_id) == current_epoch
                        else 0.0
                    )
                else:
                    epoch_gain = float(row_epoch_gain)
                cooldown_f = float(row_cooldown)
                sponsors.append(
                    {
                        "sponsor_actor_id": str(sponsor_id),
                        "rep": rep_f,
                        "locked_rep": locked_f,
                        "available_rep": available_f,
                        "epoch_gain": epoch_gain,
                        "cooldown_until": cooldown_f if cooldown_f > now else None,
                        "dismissal_streak": streaks.get(sponsor_id, 0),
                        "created_at": float(created_at),
                        "updated_at": float(updated_at),
                    }
                )
            return {
                "reputation_config": asdict(cfg) if cfg is not None else None,
                "scheduler_config": (
                    asdict(sched_cfg) if sched_cfg is not None else None
                ),
                "epoch_id": current_epoch,
                "sponsors": sponsors,
            }

    def list_rep_ledger(
        self,
        *,
        sponsor_actor_id: str | None = None,
        kind: str | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, object]:
        """Return cursor-paginated append-only reputation ledger entries."""
        from .handlers import ServiceError

        if not 1 <= limit <= MAX_PAGE_LIMIT:
            raise ServiceError(
                code=ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                message="Invalid page limit",
            )
        before_id: int | None = None
        if cursor is not None:
            try:
                before_id = int(cursor)
                if before_id <= 0 or str(before_id) != cursor:
                    raise ValueError
            except ValueError as exc:
                raise ServiceError(
                    code=ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                    message="Invalid cursor for reputation ledger",
                ) from exc
        predicates: list[str] = []
        params: list[object] = []
        if sponsor_actor_id is not None:
            predicates.append("sponsor_actor_id=?")
            params.append(sponsor_actor_id)
        if kind is not None:
            predicates.append("kind=?")
            params.append(kind)
        if node_id is not None:
            predicates.append("node_id=?")
            params.append(node_id)
        if before_id is not None:
            predicates.append("id<?")
            params.append(before_id)
        where = f"WHERE {' AND '.join(predicates)} " if predicates else ""
        params.append(limit + 1)
        with self.transaction(write=False):
            rows = self._db.execute(
                "SELECT id,sponsor_actor_id,kind,node_id,tx_id,gate,attestation_id,"
                "delta,actual_slashed,settle_at,ref_event_id,created_at,cause_tx_id "
                f"FROM rep_ledger {where}ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = str(page_rows[-1][0]) if has_more and page_rows else None
        items = [
            {
                "id": int(r[0]),
                "sponsor_actor_id": str(r[1]),
                "kind": str(r[2]),
                "node_id": str(r[3]) if r[3] is not None else None,
                "tx_id": str(r[4]) if r[4] is not None else None,
                "gate": str(r[5]) if r[5] is not None else None,
                "attestation_id": str(r[6]) if r[6] is not None else None,
                "delta": float(r[7]),
                "actual_slashed": float(r[8]),
                "settle_at": float(r[9]) if r[9] is not None else None,
                "ref_event_id": int(r[10]) if r[10] is not None else None,
                "created_at": float(r[11]),
                "cause_tx_id": str(r[12]) if r[12] is not None else None,
            }
            for r in page_rows
        ]
        return {"items": items, "next_cursor": next_cursor}

    def list_actor_pair_stats(
        self, *, now: float, limit: int = 200
    ) -> dict[str, object]:
        """Return pairwise interaction counts for diminishing-returns diagnostics."""
        from .handlers import ServiceError

        if not 1 <= limit <= MAX_PAGE_LIMIT:
            raise ServiceError(
                code=ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                message="Invalid page limit",
            )
        cfg = self.reputation_config
        current_epoch = (
            math.floor(now / cfg.epoch_duration_sec) if cfg is not None else None
        )
        with self.transaction(write=False):
            if current_epoch is not None:
                rows = self._db.execute(
                    "SELECT sponsor_a,sponsor_b,count,window_ts "
                    "FROM actor_pair_stats WHERE window_ts=? "
                    "ORDER BY count DESC, sponsor_a ASC, sponsor_b ASC LIMIT ?",
                    (current_epoch, limit),
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT sponsor_a,sponsor_b,count,window_ts "
                    "FROM actor_pair_stats "
                    "ORDER BY count DESC, sponsor_a ASC, sponsor_b ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return {
            "epoch_id": current_epoch,
            "items": [
                {
                    "sponsor_a": str(a),
                    "sponsor_b": str(b),
                    "count": int(cnt),
                    "window_ts": int(win),
                }
                for a, b, cnt, win in rows
            ],
        }
