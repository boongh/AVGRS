"""Per-reader node visibility within a single SQLite snapshot."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from avgrs.core.types import ACTIVE_STAGES, NodeRejectedEvent, NodeStage

if TYPE_CHECKING:
    from avgrs.core.types import ProjectedNode

    from .adapters import OperationalConfig


@dataclass(frozen=True)
class Visibility:
    hidden: frozenset[str] = frozenset()
    owned_private: frozenset[str] = frozenset()
    private_disputes: frozenset[str] = frozenset()
    private_leases: frozenset[str] = frozenset()
    admin_directions: frozenset[str] = frozenset()

    def hide_activity(self, nid: str | None, lease_id: str | None = None) -> bool:
        return (
            nid in self.hidden
            or nid in self.owned_private
            or lease_id in self.private_leases
        )


_UNFILTERED = Visibility()
reader: ContextVar[Visibility] = ContextVar("reader", default=_UNFILTERED)


def is_private(node: ProjectedNode, config: OperationalConfig, now: float) -> bool:
    if node.effective_stage == NodeStage.REJECTED and config.rejected_unseal_delay_sec:
        rejected = next(
            e for e in node.active_chain if isinstance(e, NodeRejectedEvent)
        )
        return now < rejected.timestamp + config.rejected_unseal_delay_sec
    return config.blind_review_leases and node.effective_stage in ACTIVE_STAGES
