"""SQLite derived reputation event log (`rep_events`) and E2 attribution engine."""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING

from avgrs.core import (
    GateType,
    NodeRejectedEvent,
    NodeStage,
    StageAdvancedEvent,
    TxVoidedEvent,
)
from avgrs.core.projection import project
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import MAX_PAGE_LIMIT

from .scheduling import AssignmentSchedulerConfig, ReputationConfig

if TYPE_CHECKING:
    from avgrs.core.types import NodeEvent, ProjectedNode

    from .adapters import (
        Clock,
        DirectionRecord,
        DisputeRecord,
        NodeView,
        StageAttestation,
    )


REPUTATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS actor_reputation(
  sponsor_actor_id TEXT PRIMARY KEY, rep REAL NOT NULL, epoch_gain REAL NOT NULL,
  epoch_id INTEGER NOT NULL, cooldown_until REAL NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rep_events(
  commit_seq INTEGER PRIMARY KEY AUTOINCREMENT,
  sponsor_actor_id TEXT NOT NULL,
  rule TEXT NOT NULL,
  reason TEXT NOT NULL,
  node_id TEXT,
  tx_id TEXT,
  target_tx_id TEXT,
  gate TEXT,
  attestation_id TEXT,
  credit_delta REAL NOT NULL,
  slash_amount REAL NOT NULL,
  settle_at REAL NOT NULL,
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS rep_events_actor
  ON rep_events(sponsor_actor_id, created_at, commit_seq);
CREATE INDEX IF NOT EXISTS rep_events_node ON rep_events(node_id, tx_id);
CREATE INDEX IF NOT EXISTS rep_events_att ON rep_events(attestation_id);
CREATE INDEX IF NOT EXISTS rep_events_reason ON rep_events(reason, commit_seq);
CREATE TABLE IF NOT EXISTS attribution_reviews(
  review_id TEXT PRIMARY KEY,
  direction_id TEXT NOT NULL REFERENCES directions(id),
  node_id TEXT NOT NULL REFERENCES nodes(id),
  rejection_tx_id TEXT NOT NULL,
  attempt_epoch INTEGER NOT NULL,
  status TEXT NOT NULL,
  created_at REAL NOT NULL,
  deadline REAL NOT NULL,
  resolved_at REAL,
  resolved_by TEXT,
  verdict_signers_json TEXT NOT NULL,
  submission_json TEXT,
  UNIQUE(node_id, rejection_tx_id));
CREATE INDEX IF NOT EXISTS attribution_by_status
  ON attribution_reviews(status, deadline);
CREATE INDEX IF NOT EXISTS attribution_by_node
  ON attribution_reviews(node_id, status);
CREATE TABLE IF NOT EXISTS rollback_exclusions(
  node TEXT, tx TEXT, sponsor TEXT, PRIMARY KEY(node,tx,sponsor));
CREATE TABLE IF NOT EXISTS dispute_policy(
  id TEXT PRIMARY KEY, sponsor TEXT, node TEXT, target TEXT, bond REAL,
  decision TEXT, resolved REAL);
CREATE INDEX IF NOT EXISTS dispute_history ON dispute_policy(sponsor,resolved);
CREATE TABLE IF NOT EXISTS actor_pair_stats(
  sponsor_a TEXT, sponsor_b TEXT, count INTEGER NOT NULL, window_ts INTEGER NOT NULL,
  PRIMARY KEY(sponsor_a,sponsor_b));
"""

VALID_REJECTION_SCOPES = frozenset(
    {
        "EMPIRICAL_FAILURE",
        "HYPOTHESIS_INVALID",
        "EVIDENCE_INVALID",
        "HYPOTHESIS_AND_EVIDENCE_INVALID",
        "UNDETERMINED",
    }
)


@dataclass(frozen=True, slots=True)
class AttributionReviewRecord:
    """Service-layer post-verdict attribution review (never appends NodeEvents)."""

    review_id: str
    direction_id: str
    node_id: str
    rejection_tx_id: str
    attempt_epoch: int
    status: str
    created_at: float
    deadline: float
    resolved_at: float | None
    resolved_by: str | None
    verdict_signers: tuple[str, ...]
    submission: dict[str, object] | None = None


@dataclass(slots=True)
class _PendingCredits:
    """Admin projection collected during the same pass as settled balances."""

    total: float = 0.0
    next_at: float | None = None

    def add(self, amount: float, due: float | None = None) -> None:
        if amount <= 0:
            return
        self.total += amount
        if due is not None and (self.next_at is None or due < self.next_at):
            self.next_at = due


@dataclass(frozen=True, slots=True)
class _NodeFoldState:
    projected: ProjectedNode
    direction: DirectionRecord
    effective_overturn_targets: frozenset[str]
    permanently_undone_voids: frozenset[str]
    attribution_outcomes: Mapping[str, str]


def _trace_node_history(
    events: Sequence[NodeEvent],
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Mirror core projection undo/redo stack for bounty & slash derivation."""
    if not events:
        return frozenset(), frozenset(), frozenset()
    active: list[NodeEvent] = [events[0]]
    pending: list[tuple[str, list[NodeEvent]]] = []
    last_redo: tuple[str, str] | None = None
    undo_target: dict[str, str] = {}
    permanently_undone_voids: set[str] = set()

    for event in events[1:]:
        if isinstance(event, TxVoidedEvent):
            target = event.target_tx_id
            if pending and target == pending[-1][0]:
                undone_void_tx, suffix = pending.pop()
                permanently_undone_voids.add(undone_void_tx)
                active.extend(suffix)
                last_redo = (event.tx_id, suffix[0].tx_id)
            else:
                if last_redo and target == last_redo[0]:
                    target = last_redo[1]
                index = next(
                    (i for i, e in enumerate(active) if e.tx_id == target), None
                )
                if index is not None:
                    pending.append((event.tx_id, active[index:]))
                    active = active[:index]
                    undo_target[event.tx_id] = target
                last_redo = None
        else:
            active.append(event)
            pending.clear()
            last_redo = None

    effective_targets = frozenset(
        target
        for void_tx, target in undo_target.items()
        if void_tx not in permanently_undone_voids
    )
    return (
        frozenset(e.tx_id for e in active),
        effective_targets,
        frozenset(permanently_undone_voids),
    )


def _apply_attribution_vote(
    payload: Mapping[str, object],
    sem_att_ids: Sequence[str],
    ev_att_ids: Sequence[str],
    fault_counts: dict[str, int],
    clear_counts: dict[str, int],
) -> None:
    """Tally one verdict or attribution vote independently across contributions."""
    if payload.get("verdict") == "PASS":
        return
    scope = payload.get("rejection_scope") or "EMPIRICAL_FAILURE"
    if scope == "UNDETERMINED":
        return
    if scope == "EMPIRICAL_FAILURE":
        for aid in sem_att_ids:
            clear_counts[aid] += 1
        for aid in ev_att_ids:
            clear_counts[aid] += 1
        return
    if scope == "HYPOTHESIS_INVALID":
        for aid in sem_att_ids:
            fault_counts[aid] += 1
        for aid in ev_att_ids:
            clear_counts[aid] += 1
        return
    if scope in ("EVIDENCE_INVALID", "HYPOTHESIS_AND_EVIDENCE_INVALID"):
        if scope == "HYPOTHESIS_AND_EVIDENCE_INVALID":
            for aid in sem_att_ids:
                fault_counts[aid] += 1
        else:
            for aid in sem_att_ids:
                clear_counts[aid] += 1
        raw_indices = payload.get("fault_attestation_indices")
        if raw_indices is None:
            faulted = set(range(len(ev_att_ids)))
        else:
            faulted = {int(i) for i in raw_indices}  # type: ignore[union-attr]
        for idx, aid in enumerate(ev_att_ids):
            if idx in faulted:
                fault_counts[aid] += 1
            else:
                clear_counts[aid] += 1


def evaluate_acceptance_attribution(
    *,
    sem_att_ids: Sequence[str],
    ev_att_ids: Sequence[str],
    verdict_votes: Sequence[StageAttestation],
    review: AttributionReviewRecord | None,
    now: float,
) -> tuple[dict[str, str], bool]:
    """Compute per-contribution attribution outcomes for a rejection.

    Outcomes are `CONFIRMED_FAULT`, `CLEAR`, `NEUTRAL`, or `PENDING`.
    Returns `(outcomes_by_att_id, needs_tiebreaker)`.
    """
    all_ids = [*sem_att_ids, *ev_att_ids]
    fault_counts = {aid: 0 for aid in all_ids}
    clear_counts = {aid: 0 for aid in all_ids}

    for vote in verdict_votes:
        _apply_attribution_vote(
            vote.payload, sem_att_ids, ev_att_ids, fault_counts, clear_counts
        )

    fail_count = sum(1 for v in verdict_votes if v.payload.get("verdict") == "FAIL")
    total_verdict_votes = len(verdict_votes)

    if fail_count <= 1:
        outcomes = {
            aid: "CLEAR" if clear_counts[aid] >= 1 else "NEUTRAL" for aid in all_ids
        }
        return outcomes, False

    # k >= 2: evaluate verdict votes first, then apply optional 3rd attribution vote.
    if review is None:
        outcomes: dict[str, str] = {}
        needs_tiebreaker = False
        for aid in all_ids:
            if fault_counts[aid] >= 2:
                outcomes[aid] = "CONFIRMED_FAULT"
            elif clear_counts[aid] >= 2:
                outcomes[aid] = "CLEAR"
            elif total_verdict_votes == 2 and (
                fault_counts[aid] == 1 or clear_counts[aid] == 1
            ):
                outcomes[aid] = "PENDING"
                needs_tiebreaker = True
            else:
                outcomes[aid] = "NEUTRAL"
        return outcomes, needs_tiebreaker

    eff_status = (
        "EXPIRED"
        if review.status == "OPEN" and now >= review.deadline
        else review.status
    )
    if eff_status == "RESOLVED" and review.submission is not None:
        _apply_attribution_vote(
            review.submission, sem_att_ids, ev_att_ids, fault_counts, clear_counts
        )
        outcomes = {}
        for aid in all_ids:
            if fault_counts[aid] >= 2:
                outcomes[aid] = "CONFIRMED_FAULT"
            elif clear_counts[aid] >= 2:
                outcomes[aid] = "CLEAR"
            else:
                outcomes[aid] = "NEUTRAL"
        return outcomes, False

    if eff_status == "OPEN":
        outcomes = {}
        for aid in all_ids:
            if fault_counts[aid] >= 2:
                outcomes[aid] = "CONFIRMED_FAULT"
            elif clear_counts[aid] >= 2:
                outcomes[aid] = "CLEAR"
            elif total_verdict_votes == 2 and (
                fault_counts[aid] == 1 or clear_counts[aid] == 1
            ):
                outcomes[aid] = "PENDING"
            else:
                outcomes[aid] = "NEUTRAL"
        return outcomes, False

    # EXPIRED / EXHAUSTED / CANCELLED -> unresolved contributions finalize as NEUTRAL.
    outcomes = {}
    for aid in all_ids:
        if fault_counts[aid] >= 2:
            outcomes[aid] = "CONFIRMED_FAULT"
        elif clear_counts[aid] >= 2:
            outcomes[aid] = "CLEAR"
        else:
            outcomes[aid] = "NEUTRAL"
    return outcomes, False


class SqliteReputation:
    """Use the state store's connection and transaction for every reputation write."""

    _db: sqlite3.Connection
    reputation_config: ReputationConfig | None = None
    scheduler_config: AssignmentSchedulerConfig | None = None
    _clock: Clock | None = None
    _last_now: float | None = None

    if TYPE_CHECKING:

        def transaction(
            self, *, write: bool = True
        ) -> AbstractContextManager[None]: ...

        def _direction(self, id_: str) -> DirectionRecord: ...

        def _node(self, node_id: str, now: float) -> NodeView: ...

        def get_node_events(self, node_id: str) -> tuple[NodeEvent, ...]: ...

        def _attestations_for_tx(
            self, node_id: str, tx_id: str
        ) -> tuple[StageAttestation, ...]: ...

        def _open_reputation_dispute_targets(self, now: float) -> set[str]: ...

    def _current_now(self, now: float | None = None) -> float:
        if now is not None:
            return float(now)
        if self._clock is not None:
            return float(self._clock.now())
        try:
            row = self._db.execute("SELECT ts FROM clock WHERE id=1").fetchone()
            if row is not None:
                return float(row[0])
        except sqlite3.OperationalError:
            pass
        if self._last_now is not None:
            return float(self._last_now)
        return time.time()

    def _append_rep_event(
        self,
        *,
        sponsor_actor_id: str,
        rule: str,
        reason: str,
        credit_delta: float,
        slash_amount: float,
        settle_at: float,
        created_at: float,
        node_id: str | None = None,
        tx_id: str | None = None,
        target_tx_id: str | None = None,
        gate: GateType | str | None = None,
        attestation_id: str | None = None,
    ) -> int:
        gate_val = gate.value if isinstance(gate, GateType) else gate
        cur = self._db.execute(
            "INSERT INTO rep_events("
            "sponsor_actor_id,rule,reason,node_id,tx_id,target_tx_id,"
            "gate,attestation_id,credit_delta,slash_amount,settle_at,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sponsor_actor_id,
                rule,
                reason,
                node_id,
                tx_id,
                target_tx_id,
                gate_val,
                attestation_id,
                float(credit_delta),
                float(slash_amount),
                float(settle_at),
                float(created_at),
            ),
        )
        return int(cur.lastrowid)

    def _get_attribution_review(
        self, node_id: str, rejection_tx_id: str
    ) -> AttributionReviewRecord | None:
        row = self._db.execute(
            "SELECT review_id,direction_id,node_id,rejection_tx_id,attempt_epoch,"
            "status,created_at,deadline,resolved_at,resolved_by,"
            "verdict_signers_json,submission_json "
            "FROM attribution_reviews WHERE node_id=? AND rejection_tx_id=?",
            (node_id, rejection_tx_id),
        ).fetchone()
        if row is None:
            return None
        return self._decode_attribution_row(row)

    def _get_attribution_review_by_id(
        self, review_id: str
    ) -> AttributionReviewRecord | None:
        row = self._db.execute(
            "SELECT review_id,direction_id,node_id,rejection_tx_id,attempt_epoch,"
            "status,created_at,deadline,resolved_at,resolved_by,"
            "verdict_signers_json,submission_json "
            "FROM attribution_reviews WHERE review_id=?",
            (review_id,),
        ).fetchone()
        if row is None:
            return None
        return self._decode_attribution_row(row)

    @staticmethod
    def _decode_attribution_row(row: tuple[object, ...]) -> AttributionReviewRecord:
        signers = tuple(str(s) for s in json.loads(str(row[10])))
        submission = json.loads(str(row[11])) if row[11] is not None else None
        return AttributionReviewRecord(
            review_id=str(row[0]),
            direction_id=str(row[1]),
            node_id=str(row[2]),
            rejection_tx_id=str(row[3]),
            attempt_epoch=int(row[4]),  # type: ignore[arg-type]
            status=str(row[5]),
            created_at=float(row[6]),  # type: ignore[arg-type]
            deadline=float(row[7]),  # type: ignore[arg-type]
            resolved_at=float(row[8]) if row[8] is not None else None,  # type: ignore[arg-type]
            resolved_by=str(row[9]) if row[9] is not None else None,
            verdict_signers=signers,
            submission=submission,
        )

    def _expire_attribution_reviews(self, now: float) -> None:
        expired_ids = [
            str(r[0])
            for r in self._db.execute(
                "SELECT review_id FROM attribution_reviews "
                "WHERE status='OPEN' AND deadline<=?",
                (now,),
            ).fetchall()
        ]
        if not expired_ids:
            return
        self._db.execute(
            "UPDATE attribution_reviews SET status='EXPIRED', resolved_at=deadline "
            "WHERE status='OPEN' AND deadline<=?",
            (now,),
        )
        for review_id in expired_ids:
            self._db.execute(
                "UPDATE leases SET invalidated=? "
                "WHERE item=? AND kind='ATTRIBUTION_REVIEW' "
                "AND completed=0 AND invalidated IS NULL",
                (now, review_id),
            )
            self._db.execute(
                "DELETE FROM work_assignments "
                "WHERE item_id=? AND work_kind='ATTRIBUTION_REVIEW'",
                (review_id,),
            )

    def _node_fold_state(
        self, node_id: str, now: float, cache: dict[str, _NodeFoldState]
    ) -> _NodeFoldState:
        if node_id in cache:
            return cache[node_id]
        events = self.get_node_events(node_id)
        direction = self._direction(events[0].direction_id)
        total_voids = sum(1 for e in events if isinstance(e, TxVoidedEvent))
        policy = replace(
            direction.policy(),
            max_voids_per_node=max(direction.config.max_voids_per_node, total_voids),
        )
        projected = project(events, policy, now)
        _, effective_targets, undone_voids = _trace_node_history(events)

        attribution_outcomes: dict[str, str] = {}
        active_rejection = next(
            (
                e
                for e in projected.active_chain
                if isinstance(e, NodeRejectedEvent) and e.gate == GateType.ACCEPTANCE
            ),
            None,
        )
        if active_rejection is not None:
            sem_att_ids: list[str] = []
            ev_att_ids: list[str] = []
            for ev in projected.active_chain:
                if isinstance(ev, StageAdvancedEvent):
                    if ev.gate == GateType.SEMANTIC:
                        sem_att_ids.extend(
                            a.attestation_id
                            for a in self._attestations_for_tx(node_id, ev.tx_id)
                            if a.gate == GateType.SEMANTIC
                        )
                    elif ev.gate == GateType.EVIDENCE:
                        ev_att_ids.extend(
                            a.attestation_id
                            for a in self._attestations_for_tx(node_id, ev.tx_id)
                            if a.gate == GateType.EVIDENCE
                        )
            verdict_votes = tuple(
                a
                for a in self._attestations_for_tx(node_id, active_rejection.tx_id)
                if a.gate == GateType.ACCEPTANCE
            )
            review = self._get_attribution_review(node_id, active_rejection.tx_id)
            attribution_outcomes, _ = evaluate_acceptance_attribution(
                sem_att_ids=sem_att_ids,
                ev_att_ids=ev_att_ids,
                verdict_votes=verdict_votes,
                review=review,
                now=now,
            )

        state = _NodeFoldState(
            projected=projected,
            direction=direction,
            effective_overturn_targets=effective_targets,
            permanently_undone_voids=undone_voids,
            attribution_outcomes=attribution_outcomes,
        )
        cache[node_id] = state
        return state

    def _fold_actor(
        self,
        sponsor_actor_id: str,
        now: float,
        *,
        excluded_txs: frozenset[str] = frozenset(),
        node_cache: dict[str, _NodeFoldState] | None = None,
        open_dispute_targets: set[str] | None = None,
        pending: _PendingCredits | None = None,
    ) -> tuple[float, dict[int, tuple[float, float]]]:
        """Option B read-time chronological fold in `(created_at, commit_seq)` order."""
        # Disabled accounts have no spendable balance, including for bounty traces.
        if (
            self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()
            and self._db.execute(
                "SELECT 1 FROM users WHERE actor_id=? AND disabled_at IS NOT NULL",
                (sponsor_actor_id,),
            ).fetchone()
        ):
            return 0.0, {}
        cfg = self.reputation_config or ReputationConfig()
        cache = node_cache if node_cache is not None else {}
        held = (
            open_dispute_targets
            if open_dispute_targets is not None
            else self._open_reputation_dispute_targets(now)
        )
        rows = self._db.execute(
            "SELECT commit_seq,rule,reason,node_id,tx_id,target_tx_id,"
            "gate,attestation_id,credit_delta,slash_amount,settle_at,created_at "
            "FROM rep_events WHERE sponsor_actor_id=? "
            "ORDER BY created_at ASC, commit_seq ASC",
            (sponsor_actor_id,),
        ).fetchall()

        # An explicit zeroing closes the earlier accounting period. Neither
        # delayed settlement nor a subsequent dispute may reopen those events.
        for i in range(len(rows) - 1, -1, -1):
            if rows[i][2] == "RESET" and rows[i][10] <= now:
                rows = rows[i + 1 :]
                break
        balance = 0.0
        trace: dict[int, tuple[float, float]] = {}

        for (
            commit_seq,
            rule,
            _reason,
            node_id,
            tx_id,
            target_tx_id,
            gate,
            attestation_id,
            credit_delta,
            slash_amount,
            settle_at,
            _created_at,
        ) in rows:
            seq_i = int(commit_seq)
            credit_f = float(credit_delta)
            slash_f = float(slash_amount)
            settle_f = float(settle_at)
            step = 0.0

            if rule == "UNCONDITIONAL":
                if now >= settle_f:
                    step = credit_f
                elif pending is not None:
                    pending.add(credit_f, settle_f)
            elif rule == "TX_ACTIVE":
                if node_id is not None and tx_id is not None:
                    nstate = self._node_fold_state(str(node_id), now, cache)
                    proj = nstate.projected
                    tx_s = str(tx_id)
                    if _reason == "SHADOW_OUTLIER":
                        step = -slash_f if tx_s in proj.active_tx_ids else 0.0
                    elif tx_s not in proj.active_tx_ids:
                        if tx_s in nstate.effective_overturn_targets:
                            step = -slash_f
                        else:
                            step = 0.0
                    else:
                        attr_outcome = None
                        if (
                            gate in (GateType.SEMANTIC, GateType.EVIDENCE)
                            and attestation_id is not None
                        ):
                            attr_outcome = nstate.attribution_outcomes.get(
                                str(attestation_id)
                            )
                        if attr_outcome == "CONFIRMED_FAULT":
                            step = -slash_f
                        elif attr_outcome in ("NEUTRAL", "PENDING"):
                            if attr_outcome == "PENDING" and pending is not None:
                                pending.add(credit_f)
                            step = 0.0
                        else:
                            due = settle_f
                            expired_before_terminal = False
                            waiting_terminal = False
                            if (
                                gate in (GateType.SEMANTIC, GateType.EVIDENCE)
                                and nstate.direction.config.credit_settlement_mode
                                == "ON_TERMINAL"
                            ):
                                if proj.effective_stage == NodeStage.EXPIRED:
                                    expired_before_terminal = True
                                elif proj.effective_stage not in (
                                    NodeStage.ACCEPTED,
                                    NodeStage.REJECTED,
                                ):
                                    waiting_terminal = True
                                else:
                                    terminal = next(
                                        e
                                        for e in proj.active_chain
                                        if isinstance(e, NodeRejectedEvent)
                                        or (
                                            isinstance(e, StageAdvancedEvent)
                                            and e.to_stage == NodeStage.ACCEPTED
                                        )
                                    )
                                    due = terminal.timestamp + cfg.settle_window_sec
                            if not expired_before_terminal and tx_s not in excluded_txs:
                                on_hold = (
                                    tx_s in held
                                    and now < due + cfg.max_settlement_hold_sec
                                )
                                if waiting_terminal or on_hold:
                                    if pending is not None:
                                        pending.add(credit_f)
                                elif now >= due:
                                    step = credit_f
                                elif pending is not None:
                                    pending.add(credit_f, due)
            elif rule == "TX_VOIDED":
                if (
                    node_id is not None
                    and tx_id is not None
                    and target_tx_id is not None
                ):
                    nstate = self._node_fold_state(str(node_id), now, cache)
                    void_s = str(tx_id)
                    target_s = str(target_tx_id)
                    if (
                        void_s not in nstate.permanently_undone_voids
                        and target_s not in nstate.projected.active_tx_ids
                        and void_s not in excluded_txs
                    ):
                        on_hold = (
                            void_s in held
                            and now < settle_f + cfg.max_settlement_hold_sec
                        )
                        if now >= settle_f and not on_hold:
                            step = credit_f
                        elif pending is not None:
                            pending.add(credit_f, None if on_hold else settle_f)

            trace[seq_i] = (balance, step)
            balance = max(0.0, balance + step)

        return balance, trace

    def set_actor_reputation(
        self,
        sponsor_actor_id: str,
        *,
        rep: float,
        created_at: float,
        now: float,
    ) -> None:
        """Seed or adjust a balance. An explicit zero closes the prior period."""
        if not math.isfinite(rep) or rep < 0:
            raise ValueError("Reputation must be finite and non-negative")
        self._last_now = now
        with self.transaction():
            exists = self._db.execute(
                "SELECT 1 FROM actor_reputation WHERE sponsor_actor_id=?",
                (sponsor_actor_id,),
            ).fetchone()
            prior = (
                self._fold_actor(sponsor_actor_id, now)[0]
                if exists is not None
                else None
            )
            cfg = self.reputation_config or ReputationConfig()
            epoch = math.floor(now / cfg.epoch_duration_sec)
            self._db.execute(
                "INSERT INTO actor_reputation VALUES(?,?,0,?,0,?,?) "
                "ON CONFLICT(sponsor_actor_id) DO UPDATE SET rep=excluded.rep, "
                "updated_at=excluded.updated_at",
                (sponsor_actor_id, rep, epoch, created_at, now),
            )
            reset = prior is not None and rep == 0
            if reset or prior is None or prior != rep:
                self._append_rep_event(
                    sponsor_actor_id=sponsor_actor_id,
                    rule="UNCONDITIONAL",
                    reason="RESET" if reset else "INIT",
                    credit_delta=rep - (prior or 0.0),
                    slash_amount=0.0,
                    settle_at=now,
                    created_at=now,
                )

    def get_actor_reputation(
        self, sponsor_actor_id: str, *, now: float | None = None
    ) -> float | None:
        with self.transaction(write=False):
            row = self._db.execute(
                "SELECT 1 FROM actor_reputation WHERE sponsor_actor_id=?",
                (sponsor_actor_id,),
            ).fetchone()
            if row is None:
                return None
            eff_now = self._current_now(now)
            rep, _ = self._fold_actor(sponsor_actor_id, eff_now)
            return rep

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
        self._last_now = now
        self._expire_attribution_reviews(now)
        self._reset_rep_epoch(now)
        rows = self._db.execute(
            "SELECT sponsor_actor_id, rep FROM actor_reputation"
        ).fetchall()
        if not rows:
            return 0
        excluded_fs = frozenset(excluded) if excluded else frozenset()
        node_cache: dict[str, _NodeFoldState] = {}
        held = self._open_reputation_dispute_targets(now)
        changed = 0
        for sponsor, cached_rep in rows:
            rep, _ = self._fold_actor(
                str(sponsor),
                now,
                excluded_txs=excluded_fs,
                node_cache=node_cache,
                open_dispute_targets=held,
            )
            if rep != float(cached_rep):
                self._db.execute(
                    "UPDATE actor_reputation SET rep=?, updated_at=? "
                    "WHERE sponsor_actor_id=?",
                    (rep, now, sponsor),
                )
                changed += 1
        return changed

    def _reserve_gain(self, sponsor: str, amount: float, now: float) -> float:
        self._reset_rep_epoch(now)
        row = self._db.execute(
            "SELECT epoch_gain FROM actor_reputation WHERE sponsor_actor_id=?",
            (sponsor,),
        ).fetchone()
        if not row:
            return 0.0
        cfg = self.reputation_config
        if cfg is None:
            return 0.0
        delta = min(amount, max(0.0, cfg.epoch_gain_cap - float(row[0])))
        self._db.execute(
            "UPDATE actor_reputation SET epoch_gain=epoch_gain+? WHERE "
            "sponsor_actor_id=?",
            (delta, sponsor),
        )
        return delta

    def _frozen_slash_for(
        self, sponsor: str, gate: GateType | str | None, now: float
    ) -> float:
        cfg = self.reputation_config
        if cfg is None:
            return 0.0
        settled_rep, _ = self._fold_actor(sponsor, now)
        lam, min_s = cfg.slash_params(gate)
        return min(settled_rep, max(min_s, lam * settled_rep))

    def _credit_pending(
        self,
        sponsor: str,
        creator: str,
        tx_id: str,
        att: StageAttestation,
        now: float,
    ) -> None:
        cfg = self.reputation_config
        if cfg is None:
            return
        exists = self._db.execute(
            "SELECT 1 FROM actor_reputation WHERE sponsor_actor_id=?", (sponsor,)
        ).fetchone()
        if exists is None:
            return
        self._last_now = now
        # Freeze slash against settled-only rep BEFORE this tx's own credit.
        slash_amount = self._frozen_slash_for(sponsor, att.gate, now)
        if att.gate == GateType.DISPUTE or (
            att.gate == GateType.EVIDENCE and sponsor == creator
        ):
            credit_delta = 0.0
        else:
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
                     count=CASE WHEN window_ts=excluded.window_ts
                       THEN count+1 ELSE 1 END,
                     window_ts=excluded.window_ts RETURNING count""",
                (a, b, epoch),
            ).fetchone()
            credit_delta = self._reserve_gain(sponsor, amount / pair_count, now)
        self._append_rep_event(
            sponsor_actor_id=sponsor,
            rule="TX_ACTIVE",
            reason=att.gate.value,
            node_id=att.node_id,
            tx_id=tx_id,
            gate=att.gate,
            attestation_id=att.attestation_id,
            credit_delta=credit_delta,
            slash_amount=slash_amount,
            settle_at=now + cfg.settle_window_sec,
            created_at=now,
        )

    def _signers(self, nid: str, event: NodeEvent) -> tuple[StageAttestation, ...]:
        votes = self._attestations_for_tx(nid, event.tx_id)
        if isinstance(event, NodeRejectedEvent) and event.gate == GateType.DISPUTE:
            void = self._db.execute(
                "SELECT tx FROM events WHERE node=? AND seq=?", (nid, event.seq - 1)
            ).fetchone()
            return self._attestations_for_tx(nid, void[0])
        if getattr(event, "gate", None) in (GateType.ACCEPTANCE, GateType.SEMANTIC):
            verdict = "FAIL" if isinstance(event, NodeRejectedEvent) else "PASS"
            return tuple(a for a in votes if a.payload["verdict"] == verdict)
        return votes

    def _maybe_open_attribution_review(
        self,
        view: NodeView,
        event: NodeRejectedEvent,
        now: float,
        *,
        structurally_eligible_count: int | None = None,
    ) -> AttributionReviewRecord | None:
        """Open (or immediately mark EXHAUSTED) a post-verdict attribution review."""
        nid = view.projected.node_id
        direction = self._direction(view.projected.direction_id)
        sem_att_ids: list[str] = []
        ev_att_ids: list[str] = []
        for ev in view.projected.active_chain:
            if isinstance(ev, StageAdvancedEvent):
                if ev.gate == GateType.SEMANTIC:
                    sem_att_ids.extend(
                        a.attestation_id
                        for a in self._attestations_for_tx(nid, ev.tx_id)
                        if a.gate == GateType.SEMANTIC
                    )
                elif ev.gate == GateType.EVIDENCE:
                    ev_att_ids.extend(
                        a.attestation_id
                        for a in self._attestations_for_tx(nid, ev.tx_id)
                        if a.gate == GateType.EVIDENCE
                    )
        verdict_votes = tuple(
            a
            for a in self._attestations_for_tx(nid, event.tx_id)
            if a.gate == GateType.ACCEPTANCE
        )
        _, needs_tiebreaker = evaluate_acceptance_attribution(
            sem_att_ids=sem_att_ids,
            ev_att_ids=ev_att_ids,
            verdict_votes=verdict_votes,
            review=None,
            now=now,
        )
        if not needs_tiebreaker:
            return None

        verdict_signers = tuple(
            sorted({a.sponsor_actor_id or a.actor_id for a in verdict_votes})
        )
        review_id = secrets.token_hex(16)
        deadline = now + direction.config.stage_ttls.evidenced_sec
        exhausted = (
            structurally_eligible_count is not None and structurally_eligible_count == 0
        )
        status = "EXHAUSTED" if exhausted else "OPEN"
        resolved_at = now if exhausted else None
        self._db.execute(
            "INSERT INTO attribution_reviews("
            "review_id,direction_id,node_id,rejection_tx_id,attempt_epoch,"
            "status,created_at,deadline,resolved_at,resolved_by,"
            "verdict_signers_json,submission_json"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (
                review_id,
                direction.direction_id,
                nid,
                event.tx_id,
                view.attempt_epoch,
                status,
                now,
                deadline,
                resolved_at,
                None,
                json.dumps(list(verdict_signers)),
            ),
        )
        return AttributionReviewRecord(
            review_id=review_id,
            direction_id=direction.direction_id,
            node_id=nid,
            rejection_tx_id=event.tx_id,
            attempt_epoch=view.attempt_epoch,
            status=status,
            created_at=now,
            deadline=deadline,
            resolved_at=resolved_at,
            resolved_by=None,
            verdict_signers=verdict_signers,
            submission=None,
        )

    def _reward_transition(self, view: NodeView, event: NodeEvent, now: float) -> None:
        if self.reputation_config is None:
            return
        self._last_now = now
        nid = view.projected.node_id
        winners = self._signers(nid, event)
        if getattr(event, "gate", None) == GateType.SEMANTIC:
            votes = self._attestations_for_tx(nid, event.tx_id)
            neutral = len(votes) == 2 and len(winners) == 1
            if neutral:
                winners = ()
            for vote in votes:
                if vote in winners:
                    continue
                sponsor = vote.sponsor_actor_id or vote.actor_id
                loss = (
                    0.0
                    if neutral
                    else self._frozen_slash_for(sponsor, GateType.SEMANTIC, now)
                )
                self._append_rep_event(
                    sponsor_actor_id=sponsor,
                    rule="TX_ACTIVE",
                    reason="SHADOW_NEUTRAL" if neutral else "SHADOW_OUTLIER",
                    node_id=nid,
                    tx_id=event.tx_id,
                    gate=GateType.SEMANTIC,
                    attestation_id=vote.attestation_id,
                    credit_delta=0.0,
                    slash_amount=loss,
                    settle_at=now,
                    created_at=now,
                )
        for att in winners:
            self._credit_pending(
                att.sponsor_actor_id or att.actor_id,
                view.created_by,
                event.tx_id,
                att,
                now,
            )
        self._settle_reputation(now)

    def _capture_pre_overturn_faulted(
        self,
        before: ProjectedNode,
        after: ProjectedNode,
        now: float,
    ) -> tuple[str | None, set[int]]:
        """Capture target tx and any `commit_seq` already faulted before overturn."""
        removed = before.active_tx_ids - after.active_tx_ids
        if not removed:
            return None, set()
        target_event = next(
            (e for e in before.active_chain if e.tx_id in removed), None
        )
        if target_event is None:
            return None, set()
        resolved_target = target_event.tx_id
        rows = self._db.execute(
            "SELECT commit_seq, sponsor_actor_id FROM rep_events "
            "WHERE rule='TX_ACTIVE' AND node_id=? AND tx_id=?",
            (before.node_id, resolved_target),
        ).fetchall()
        already_faulted: set[int] = set()
        if not rows:
            return resolved_target, already_faulted
        node_cache: dict[str, _NodeFoldState] = {}
        held = self._open_reputation_dispute_targets(now)
        checked_traces: dict[str, dict[int, tuple[float, float]]] = {}
        for commit_seq, sponsor in rows:
            sp = str(sponsor)
            if sp not in checked_traces:
                _, checked_traces[sp] = self._fold_actor(
                    sp, now, node_cache=node_cache, open_dispute_targets=held
                )
            _, prev_step = checked_traces[sp].get(int(commit_seq), (0.0, 0.0))
            if prev_step < 0.0:
                already_faulted.add(int(commit_seq))
        return resolved_target, already_faulted

    def _reputation_overturn(
        self,
        before: ProjectedNode,
        after: ProjectedNode,
        now: float,
        dispute: DisputeRecord,
        void_tx: str,
        *,
        rollback: bool,
        resolved_target: str | None,
        already_faulted_seqs: set[int],
        kill_reject_event: NodeRejectedEvent | None = None,
        arbiter_attestation: StageAttestation | None = None,
        node_creator: str | None = None,
    ) -> None:
        cfg = self.reputation_config
        self._last_now = now
        removed = before.active_tx_ids - after.active_tx_ids
        restored = after.active_tx_ids - before.active_tx_ids
        nid = before.node_id

        # Clear rollback_exclusions for restored txs.
        if restored:
            self._db.executemany(
                "DELETE FROM rollback_exclusions WHERE node=? AND tx=?",
                ((nid, tx) for tx in restored),
            )

        # Cancel any open attribution reviews pinned to overturned rejection txs.
        if removed:
            for tx in removed:
                open_reviews = self._db.execute(
                    "SELECT review_id FROM attribution_reviews "
                    "WHERE node_id=? AND rejection_tx_id=? AND status='OPEN'",
                    (nid, tx),
                ).fetchall()
                for (review_id,) in open_reviews:
                    self._db.execute(
                        "UPDATE attribution_reviews "
                        "SET status='CANCELLED', resolved_at=? WHERE review_id=?",
                        (now, review_id),
                    )
                    self._db.execute(
                        "UPDATE leases SET invalidated=? "
                        "WHERE item=? AND kind='ATTRIBUTION_REVIEW' "
                        "AND completed=0 AND invalidated IS NULL",
                        (now, review_id),
                    )
                    self._db.execute(
                        "DELETE FROM work_assignments "
                        "WHERE item_id=? AND work_kind='ATTRIBUTION_REVIEW'",
                        (review_id,),
                    )

        # Record rollback exclusions & cooldown ONLY for the directly targeted tx.
        if resolved_target is not None:
            target_event = next(
                (e for e in before.active_chain if e.tx_id == resolved_target), None
            )
            if target_event is not None:
                for att in self._signers(nid, target_event):
                    sponsor = att.sponsor_actor_id or att.actor_id
                    self._db.execute(
                        "INSERT OR IGNORE INTO rollback_exclusions VALUES(?,?,?)",
                        (nid, resolved_target, sponsor),
                    )
                    if cfg and rollback:
                        self._db.execute(
                            "UPDATE actor_reputation SET "
                            "cooldown_until=max(cooldown_until,?) "
                            "WHERE sponsor_actor_id=?",
                            (now + cfg.rollback_slash_cooldown_sec, sponsor),
                        )

        # Compute actual punitive deductions for newly imposed slashes on target_tx_id.
        total_actual_deduction = 0.0
        if cfg and resolved_target is not None:
            target_rows = self._db.execute(
                "SELECT commit_seq, sponsor_actor_id, slash_amount FROM rep_events "
                "WHERE rule='TX_ACTIVE' AND node_id=? AND tx_id=? "
                "ORDER BY created_at ASC, commit_seq ASC",
                (nid, resolved_target),
            ).fetchall()
            if target_rows:
                node_cache: dict[str, _NodeFoldState] = {}
                held = self._open_reputation_dispute_targets(now)
                traces: dict[str, dict[int, tuple[float, float]]] = {}
                for commit_seq, sponsor, slash_amount in target_rows:
                    seq_i = int(commit_seq)
                    slash_f = float(slash_amount)
                    if seq_i in already_faulted_seqs or slash_f <= 0.0:
                        continue
                    sp = str(sponsor)
                    if sp not in traces:
                        _, traces[sp] = self._fold_actor(
                            sp, now, node_cache=node_cache, open_dispute_targets=held
                        )
                    bal_before, step_val = traces[sp].get(seq_i, (0.0, 0.0))
                    if step_val < 0.0:
                        total_actual_deduction += min(bal_before, slash_f)

        # Fund dispute bounty strictly from newly imposed actual punitive deductions.
        if cfg and total_actual_deduction > 0.0 and cfg.bounty_fraction > 0.0:
            delta = self._reserve_gain(
                dispute.opened_by, total_actual_deduction * cfg.bounty_fraction, now
            )
            if delta > 0.0:
                self._append_rep_event(
                    sponsor_actor_id=dispute.opened_by,
                    rule="TX_VOIDED",
                    reason="DISPUTE_BOUNTY",
                    node_id=nid,
                    tx_id=void_tx,
                    target_tx_id=resolved_target or dispute.target_tx_id,
                    gate=GateType.DISPUTE,
                    credit_delta=delta,
                    slash_amount=0.0,
                    settle_at=now + cfg.settle_window_sec,
                    created_at=now,
                )

        # For UPHOLD_KILL, freeze the arbiter's DISPUTE ruling liability on reject tx.
        if cfg and kill_reject_event is not None and arbiter_attestation is not None:
            arbiter_sponsor = (
                arbiter_attestation.sponsor_actor_id or arbiter_attestation.actor_id
            )
            self._credit_pending(
                arbiter_sponsor,
                node_creator or "",
                kill_reject_event.tx_id,
                arbiter_attestation,
                now,
            )

        self._settle_reputation(now)

    def _resolve_dispute_policy(
        self, dispute: DisputeRecord, att: StageAttestation, now: float
    ) -> None:
        self._last_now = now
        decision = att.payload.get("dismissal_kind", att.payload["verdict"])
        self._db.execute(
            "UPDATE dispute_policy SET decision=?,resolved=? WHERE id=?",
            (decision, now, dispute.dispute_id),
        )
        cfg = self.reputation_config
        if cfg and decision == "FRIVOLOUS":
            exists = self._db.execute(
                "SELECT 1 FROM actor_reputation WHERE sponsor_actor_id=?",
                (dispute.opened_by,),
            ).fetchone()
            if exists is not None:
                rep, _ = self._fold_actor(
                    dispute.opened_by,
                    now,
                    excluded_txs=frozenset({dispute.target_tx_id}),
                )
                loss = min(
                    rep,
                    max(
                        cfg.min_slash,
                        cfg.frivolous_lambda * rep,
                        cfg.dispute_bond_rep,
                    ),
                )
                self._append_rep_event(
                    sponsor_actor_id=dispute.opened_by,
                    rule="UNCONDITIONAL",
                    reason="FRIVOLOUS_DISPUTE",
                    node_id=dispute.node_id,
                    tx_id=dispute.target_tx_id,
                    gate=GateType.DISPUTE,
                    attestation_id=att.attestation_id,
                    credit_delta=-loss,
                    slash_amount=0.0,
                    settle_at=now,
                    created_at=now,
                )
                self._settle_reputation(now)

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
                "SELECT epoch_gain,epoch_id,cooldown_until "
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
            rep_val, _ = self._fold_actor(sponsor_actor_id, now)
            row_epoch_gain = float(row[0])
            row_epoch_id = int(row[1])
            row_cooldown = float(row[2])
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
                "SELECT sponsor_actor_id,epoch_gain,epoch_id,cooldown_until,"
                "created_at,updated_at FROM actor_reputation"
            ).fetchall()
            node_cache: dict[str, _NodeFoldState] = {}
            held = self._open_reputation_dispute_targets(now)
            sponsors = []
            for (
                sponsor_id,
                row_epoch_gain,
                row_epoch_id,
                row_cooldown,
                created_at,
                updated_at,
            ) in rows:
                sp = str(sponsor_id)
                pending = _PendingCredits()
                rep_f, _ = self._fold_actor(
                    sp,
                    now,
                    node_cache=node_cache,
                    open_dispute_targets=held,
                    pending=pending,
                )
                locked_f = float(locked.get(sp, 0.0))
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
                        "sponsor_actor_id": sp,
                        "rep": rep_f,
                        "pending_rep": pending.total,
                        "next_settlement_at": pending.next_at,
                        "locked_rep": locked_f,
                        "available_rep": available_f,
                        "epoch_gain": epoch_gain,
                        "cooldown_until": cooldown_f if cooldown_f > now else None,
                        "dismissal_streak": streaks.get(sp, 0),
                        "created_at": float(created_at),
                        "updated_at": float(updated_at),
                    }
                )
            sponsors.sort(
                key=lambda item: (-float(item["rep"]), str(item["sponsor_actor_id"]))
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
        """Return cursor-paginated append-only `rep_events` entries."""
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
            predicates.append("(reason=? OR rule=?)")
            params.extend((kind, kind))
        if node_id is not None:
            predicates.append("node_id=?")
            params.append(node_id)
        if before_id is not None:
            predicates.append("commit_seq<?")
            params.append(before_id)
        where = f"WHERE {' AND '.join(predicates)} " if predicates else ""
        params.append(limit + 1)
        with self.transaction(write=False):
            rows = self._db.execute(
                "SELECT commit_seq,sponsor_actor_id,reason,node_id,tx_id,gate,"
                "attestation_id,credit_delta,slash_amount,settle_at,created_at,"
                "target_tx_id "
                f"FROM rep_events {where}ORDER BY commit_seq DESC LIMIT ?",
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
                "ref_event_id": None,
                "created_at": float(r[10]),
                "cause_tx_id": str(r[11]) if r[11] is not None else None,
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
