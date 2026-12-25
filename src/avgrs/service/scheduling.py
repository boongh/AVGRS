"""Configuration and selection for exclusive review assignments."""

from __future__ import annotations

import hmac
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING

from avgrs.core import GateType
from avgrs.protocol.schemas import WorkKind

if TYPE_CHECKING:
    from .adapters import LeaseCandidate


@dataclass(frozen=True, slots=True)
class ReputationConfig:
    initial_rep: float = 15.0
    audit_min_rep: float = 5.0
    review_min_rep: float | None = None
    dispute_min_rep: float = 30.0
    repin_min_rep: float | None = None
    w_max: float = 10.0
    base_rep_gain: float = 2.0
    settle_window_sec: float = 3600.0
    epoch_duration_sec: float = 86400.0
    epoch_gain_cap: float = 10.0
    min_slash: float = 1.0
    semantic_slash_lambda: float = 0.2
    acceptance_slash_lambda: float = 0.35
    evidence_rep_gain: float | None = None
    evidence_slash_lambda: float = 0.2
    dispute_slash_lambda: float | None = None
    dispute_min_slash: float | None = None
    repin_slash_lambda: float | None = None
    repin_min_slash: float | None = None
    bounty_fraction: float = 0.5
    rollback_slash_cooldown_sec: float = 60
    max_settlement_hold_sec: float = 86400
    dispute_cooldown_sec: float = 60
    frivolous_cooldown_sec: float = 300
    dispute_cooldown_multiplier: float = 2
    max_dispute_cooldown_sec: float = 86400
    dismissal_threshold: int = 3
    dismissal_window_sec: float = 86400
    dismissal_cooldown_sec: float = 600
    dispute_bond_rep: float = 0
    frivolous_lambda: float = 0.05

    def __post_init__(self) -> None:
        if self.epoch_duration_sec <= 0 or any(
            value is not None and (not math.isfinite(value) or value < 0)
            for value in (getattr(self, option.name) for option in fields(self))
        ):
            raise ValueError(
                "Use finite nonnegative reputation settings and a positive epoch"
            )
        if self.evidence_rep_gain is None:
            object.__setattr__(self, "evidence_rep_gain", self.base_rep_gain)
        if (
            not 0 <= self.bounty_fraction < 1
            or self.dismissal_threshold < 1
            or self.dispute_cooldown_multiplier < 1
        ):
            raise ValueError("Invalid bounty or dispute policy")
        if self.review_min_rep is None:
            object.__setattr__(self, "review_min_rep", min(15.0, self.dispute_min_rep))
        if self.repin_min_rep is None:
            object.__setattr__(self, "repin_min_rep", self.dispute_min_rep)
        if self.dispute_slash_lambda is None:
            object.__setattr__(
                self, "dispute_slash_lambda", self.acceptance_slash_lambda
            )
        if self.dispute_min_slash is None:
            object.__setattr__(self, "dispute_min_slash", self.min_slash)
        if self.repin_slash_lambda is None:
            object.__setattr__(self, "repin_slash_lambda", self.acceptance_slash_lambda)
        if self.repin_min_slash is None:
            object.__setattr__(self, "repin_min_slash", self.min_slash)

    def minimum(self, kind: WorkKind) -> float:
        return {
            WorkKind.SEMANTIC_AUDIT: self.audit_min_rep,
            WorkKind.ACCEPTANCE_REVIEW: self.review_min_rep,
            WorkKind.ATTRIBUTION_REVIEW: self.review_min_rep,
            WorkKind.DISPUTE_REVIEW: self.dispute_min_rep,
            WorkKind.REPIN_REVIEW: self.repin_min_rep,
        }.get(kind, 0.0)

    def slash_params(self, gate: GateType | str | None) -> tuple[float, float]:
        if gate == GateType.SEMANTIC:
            return self.semantic_slash_lambda, self.min_slash
        if gate == GateType.EVIDENCE:
            return self.evidence_slash_lambda, self.min_slash
        if gate == GateType.DISPUTE:
            return (
                self.acceptance_slash_lambda
                if self.dispute_slash_lambda is None
                else self.dispute_slash_lambda,
                self.min_slash
                if self.dispute_min_slash is None
                else self.dispute_min_slash,
            )
        if gate == GateType.REPIN:
            return (
                self.acceptance_slash_lambda
                if self.repin_slash_lambda is None
                else self.repin_slash_lambda,
                self.min_slash
                if self.repin_min_slash is None
                else self.repin_min_slash,
            )
        return self.acceptance_slash_lambda, self.min_slash


@dataclass(frozen=True, slots=True)
class AssignmentSchedulerConfig:
    assignment_ttl_sec: float = 60.0
    idle_cooldown_sec: float = 120.0
    max_release_backoff_sec: float = 3600.0
    max_active_proposals_per_sponsor: int = 20
    item_release_delay_sec: float = 0.0
    release_cooldown_sec: float = 30.0
    release_cooldown_multiplier: float = 2.0
    release_cooldown_window_sec: float = 600.0
    max_release_cooldown_sec: float = 600.0
    item_reclaim_cooldown_sec: float = 300.0

    def __post_init__(self) -> None:
        for option in fields(self):
            value = getattr(self, option.name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(
                    "Use finite nonnegative scheduler settings"
                )
        if self.release_cooldown_multiplier < 1.0:
            raise ValueError("release_cooldown_multiplier must be >= 1.0")


@dataclass(frozen=True, slots=True)
class LeaseClaimContext:
    actor_id: str
    sponsor_actor_id: str
    work_kind: WorkKind
    now: float
    created_by_by_node: Mapping[str, str] = field(default_factory=dict)
    prior_stage_actors_by_node: Mapping[str, frozenset[str]] = field(
        default_factory=dict
    )


def compute_draw_weight(rep: float, config: ReputationConfig) -> float:
    return min(config.w_max, math.sqrt(max(0.0, rep)))


class AssignedLeaseScheduler:
    """Select work and draw eligible sponsors using a deployment-local secret."""

    def __init__(
        self,
        *,
        config: AssignmentSchedulerConfig,
        rep_config: ReputationConfig,
        server_secret: bytes,
    ) -> None:
        if not server_secret:
            raise ValueError("Assignment secret cannot be empty")
        self.config = config
        self.rep_config = rep_config
        self._secret = server_secret

    def _digest(self, value: str) -> bytes:
        return hmac.digest(self._secret, value.encode(), "sha256")

    def order_candidates(
        self,
        candidates: Sequence[LeaseCandidate],
        *,
        now: float,
    ) -> tuple[LeaseCandidate, ...]:
        return tuple(
            sorted(
                candidates,
                key=lambda c: (
                    c.stage_deadline is None,
                    self._digest(f"work:{c.work_kind}:{c.item_id}:{now}"),
                ),
            )
        )

    def select_candidate(
        self,
        candidates: Sequence[LeaseCandidate],
        context: LeaseClaimContext,
    ) -> LeaseCandidate | None:
        backlog: dict[str, int] = {}
        for candidate in candidates:
            owner = context.created_by_by_node.get(candidate.node_id, "")
            backlog[owner] = backlog.get(owner, 0) + 1
        return min(
            candidates,
            key=lambda c: (
                backlog[context.created_by_by_node.get(c.node_id, "")],
                c.stage_deadline is None,
                c.stage_deadline or 0.0,
                c.created_at,
            ),
            default=None,
        )

    def draw_sponsor(
        self,
        item_id: str,
        work_kind: WorkKind,
        now: float,
        eligible: Mapping[str, float],
    ) -> str | None:
        def priority(sponsor: str) -> float:
            raw = (
                int.from_bytes(
                    self._digest(f"sponsor:{item_id}:{work_kind}:{now}:{sponsor}")[:7],
                )
                >> 3
            )
            uniform = (raw + 1) / (2**53 + 1)
            weight = compute_draw_weight(eligible[sponsor], self.rep_config)
            return -math.log(uniform) / (weight or 1.0)

        return min(sorted(eligible), key=priority, default=None)
