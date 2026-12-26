"""Deterministic topology exports over a single snapshot of projected nodes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING

from avgrs.core.types import JsonObject
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import LineageDirection

if TYPE_CHECKING:
    from .adapters import NodeView


def _export(nodes: dict[str, NodeView], include_info: bool) -> dict:
    summaries, structural, citations = [], [], []
    for nid, view in nodes.items():
        p = view.projected
        summaries.append(
            dict(
                node_id=nid,
                direction_id=p.direction_id,
                lineage_kind=p.lineage_kind,
                effective_stage=p.effective_stage,
                head_tx_id=p.head_tx_id,
                tainted=view.taint.tainted,
                disputes=asdict(view.disputes),
                metrics=view.metrics,
                summaries=view.summaries,
                created_at=view.created_at,
            )
        )
        for pin in p.effective_parents:
            if pin.parent_node_id in nodes:
                structural.append(
                    dict(
                        **asdict(pin),
                        child_node_id=nid,
                        direction_id=p.direction_id,
                        lineage_kind=p.lineage_kind,
                        pin_valid=(nid, pin) not in view.taint.broken_pins,
                    )
                )
        if include_info:
            citations.extend(
                asdict(e)
                for e in view.informational_edges
                if e.active and e.target_node_id in nodes
            )
    return dict(
        nodes=summaries, structural_edges=structural, informational_edges=citations
    )


class GraphQueries:
    """Shared graph queries for stores exposing a consistent _nodes snapshot."""

    def get_direction_graph(
        self, direction_id: str, *, now: float, include_informational: bool = True
    ) -> JsonObject:
        with self.transaction(write=False):
            nodes = self._nodes(now, direction_id)
            return dict(
                direction_id=direction_id,
                generated_at=now,
                **_export(nodes, include_informational),
            )

    def get_node_lineage(
        self,
        node_id: str,
        *,
        now: float,
        direction: LineageDirection = LineageDirection.BOTH,
        depth: int = 3,
        include_informational: bool = False,
    ) -> JsonObject:
        return self._neighborhood(
            [node_id], now, direction, depth, include_informational, True
        )

    def extract_subgraph(
        self,
        *,
        now: float,
        seed_node_ids: Sequence[str],
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
    ) -> JsonObject:
        return self._neighborhood(
            seed_node_ids,
            now,
            LineageDirection.BOTH,
            depth,
            include_informational,
            include_cross_direction,
        )

    def _neighborhood(
        self,
        seeds: Sequence[str],
        now: float,
        direction: LineageDirection,
        depth: int,
        info: bool,
        cross: bool,
    ) -> JsonObject:
        from .handlers import ServiceError

        with self.transaction(write=False):
            nodes = self._nodes(now)
        selected = set(seeds)
        if selected - nodes.keys():
            raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Unknown seed")
        neighbors: dict[str, set[str]] = defaultdict(set)
        for nid, view in nodes.items():
            targets = [p.parent_node_id for p in view.projected.parents]
            if info:
                targets.extend(
                    e.target_node_id
                    for e in view.informational_edges
                    if e.active
                    and (cross or e.source_direction_id == e.target_direction_id)
                )
            for target in targets:
                if target not in nodes:
                    continue
                if direction != LineageDirection.DESCENDANTS:
                    neighbors[nid].add(target)
                if direction != LineageDirection.ANCESTORS:
                    neighbors[target].add(nid)
        frontier = selected.copy()
        for _ in range(depth):
            frontier = {n for v in frontier for n in neighbors[v]} - selected
            if not frontier:
                break
            selected.update(frontier)
        graph = _export({k: v for k, v in nodes.items() if k in selected}, info)
        if not cross:
            graph["informational_edges"] = [
                e
                for e in graph["informational_edges"]
                if e["source_direction_id"] == e["target_direction_id"]
            ]
        return dict(seed_node_ids=list(seeds), **graph)
