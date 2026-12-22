import type {
  BaseNodeStage,
  DirectionGraphResponse,
  DirectionResponse,
  GraphNodeSummary,
  InformationalEdgeRecord,
  NodeEvent,
  NodeStage,
  StructuralEdgeRecord,
} from '../../api/types';

export const NODE_WIDTH = 228;
export const NODE_HEIGHT = 86;
const COL_GAP = 88;
const ROW_GAP = 32;
const CANVAS_PAD = 48;

export interface LayoutNode {
  node: GraphNodeSummary;
  rank: number;
  row: number;
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface DagLayoutResult {
  nodes: LayoutNode[];
  nodeMap: Map<string, LayoutNode>;
  width: number;
  height: number;
  maxRank: number;
}

export function routeInformationalEdge(source: LayoutNode, target: LayoutNode) {
  if (source.rank === target.rank) {
    // Keep links between stacked cards in the gutter so the full path stays visible.
    const direction = Math.sign(target.y - source.y);
    const x = direction > 0 ? source.x + source.width : source.x;
    const y1 = source.y + source.height / 2;
    const y2 = target.y + target.height / 2;
    const gutterX = x + direction * 32;
    const bend = direction * 8;
    const turnX = gutterX - bend;
    const path = [
      `M ${x} ${y1} H ${turnX}`,
      `Q ${gutterX} ${y1}, ${gutterX} ${y1 + bend}`,
      `V ${y2 - bend}`,
      `Q ${gutterX} ${y2}, ${turnX} ${y2}`,
      `H ${x}`,
    ].join(' ');
    return { path, labelX: gutterX, labelY: (y1 + y2) / 2, labelAngle: -90 };
  }

  const x1 = source.x + source.width / 2;
  const x2 = target.x + target.width / 2;
  const y1 = source.y;
  const y2 = target.y;
  const arch = Math.min(72, 26 + Math.abs(x2 - x1) * 0.14);
  const controlY = Math.min(y1, y2) - arch;
  const labelX = (x1 + x2) / 2;
  return {
    path: `M ${x1} ${y1} Q ${labelX} ${controlY}, ${x2} ${y2}`,
    labelX,
    labelY: (y1 + 2 * controlY + y2) / 4,
    labelAngle: 0,
  };
}

/**
 * Computes structural depth (longest path from a root node) for every node.
 */
export function computeStructuralDepths(
  nodes: GraphNodeSummary[],
  structuralEdges: StructuralEdgeRecord[],
): Map<string, number> {
  const parentsByChild = new Map<string, string[]>();
  const childrenByParent = new Map<string, string[]>();
  const inDegree = new Map<string, number>();

  for (const n of nodes) {
    parentsByChild.set(n.node_id, []);
    childrenByParent.set(n.node_id, []);
    inDegree.set(n.node_id, 0);
  }

  for (const e of structuralEdges) {
    if (!inDegree.has(e.parent_node_id) || !inDegree.has(e.child_node_id)) {
      continue;
    }
    parentsByChild.get(e.child_node_id)!.push(e.parent_node_id);
    childrenByParent.get(e.parent_node_id)!.push(e.child_node_id);
    inDegree.set(e.child_node_id, (inDegree.get(e.child_node_id) ?? 0) + 1);
  }

  // Kahn's topological sort with deterministic tie-breaking by created_at then node_id
  const nodeById = new Map(nodes.map((n) => [n.node_id, n]));
  const queue: string[] = [];
  for (const n of nodes) {
    if ((inDegree.get(n.node_id) ?? 0) === 0) {
      queue.push(n.node_id);
    }
  }
  queue.sort((a, b) => {
    const na = nodeById.get(a)!;
    const nb = nodeById.get(b)!;
    return na.created_at - nb.created_at || a.localeCompare(b);
  });

  const depth = new Map<string, number>();
  let idx = 0;
  while (idx < queue.length) {
    const id = queue[idx++];
    if (id === undefined) continue;
    const parents = parentsByChild.get(id) ?? [];
    let d = 0;
    for (const p of parents) {
      d = Math.max(d, (depth.get(p) ?? 0) + 1);
    }
    depth.set(id, d);

    for (const c of childrenByParent.get(id) ?? []) {
      const nextDeg = (inDegree.get(c) ?? 1) - 1;
      inDegree.set(c, nextDeg);
      if (nextDeg === 0) {
        queue.push(c);
      }
    }
  }

  // Safety fallback for any unvisited nodes
  for (const n of nodes) {
    if (!depth.has(n.node_id)) {
      depth.set(n.node_id, 0);
    }
  }

  return depth;
}

/**
 * Deterministic left-to-right layered topological DAG layout with
 * parent-barycenter vertical ordering to minimize edge crossings.
 */
export function computeDagLayout(
  nodes: GraphNodeSummary[],
  structuralEdges: StructuralEdgeRecord[],
): DagLayoutResult {
  if (nodes.length === 0) {
    return {
      nodes: [],
      nodeMap: new Map(),
      width: 640,
      height: 360,
      maxRank: 0,
    };
  }

  const depths = computeStructuralDepths(nodes, structuralEdges);
  const parentsByChild = new Map<string, string[]>();
  for (const n of nodes) parentsByChild.set(n.node_id, []);
  for (const e of structuralEdges) {
    if (parentsByChild.has(e.child_node_id) && depths.has(e.parent_node_id)) {
      parentsByChild.get(e.child_node_id)!.push(e.parent_node_id);
    }
  }

  const columns = new Map<number, GraphNodeSummary[]>();
  let maxRank = 0;
  for (const n of nodes) {
    const r = depths.get(n.node_id) ?? 0;
    maxRank = Math.max(maxRank, r);
    const list = columns.get(r);
    if (list) {
      list.push(n);
    } else {
      columns.set(r, [n]);
    }
  }

  // Order column 0 by created_at, then each subsequent column by parent barycenter
  const rowIndex = new Map<string, number>();
  for (let r = 0; r <= maxRank; r++) {
    const col = columns.get(r) ?? [];
    if (r === 0) {
      col.sort((a, b) => a.created_at - b.created_at || a.node_id.localeCompare(b.node_id));
    } else {
      col.sort((a, b) => {
        const pa = parentsByChild.get(a.node_id) ?? [];
        const pb = parentsByChild.get(b.node_id) ?? [];
        const avgA =
          pa.length > 0
            ? pa.reduce((acc, p) => acc + (rowIndex.get(p) ?? 0), 0) / pa.length
            : Number.MAX_SAFE_INTEGER;
        const avgB =
          pb.length > 0
            ? pb.reduce((acc, p) => acc + (rowIndex.get(p) ?? 0), 0) / pb.length
            : Number.MAX_SAFE_INTEGER;
        if (avgA !== avgB) return avgA - avgB;
        return a.created_at - b.created_at || a.node_id.localeCompare(b.node_id);
      });
    }
    col.forEach((n, i) => rowIndex.set(n.node_id, i));
  }

  let maxColSize = 1;
  for (const col of columns.values()) {
    maxColSize = Math.max(maxColSize, col.length);
  }

  const totalHeight =
    CANVAS_PAD * 2 + maxColSize * NODE_HEIGHT + Math.max(0, maxColSize - 1) * ROW_GAP;
  const totalWidth =
    CANVAS_PAD * 2 + (maxRank + 1) * NODE_WIDTH + maxRank * COL_GAP;

  const layoutNodes: LayoutNode[] = [];
  const nodeMap = new Map<string, LayoutNode>();

  for (let r = 0; r <= maxRank; r++) {
    const col = columns.get(r) ?? [];
    const colHeight = col.length * NODE_HEIGHT + Math.max(0, col.length - 1) * ROW_GAP;
    const startY = Math.max(CANVAS_PAD, (totalHeight - colHeight) / 2);

    col.forEach((node, row) => {
      const x = CANVAS_PAD + r * (NODE_WIDTH + COL_GAP);
      const y = startY + row * (NODE_HEIGHT + ROW_GAP);
      const ln: LayoutNode = {
        node,
        rank: r,
        row,
        x,
        y,
        width: NODE_WIDTH,
        height: NODE_HEIGHT,
      };
      layoutNodes.push(ln);
      nodeMap.set(node.node_id, ln);
    });
  }

  return {
    nodes: layoutNodes,
    nodeMap,
    width: Math.max(640, totalWidth),
    height: Math.max(360, totalHeight),
    maxRank,
  };
}

/**
 * Returns the set of node IDs involved in tainted subtrees (tainted nodes
 * plus the broken-pin root ancestors causing the taint).
 */
export function computeTaintedSubtreeIds(
  nodes: GraphNodeSummary[],
  structuralEdges: StructuralEdgeRecord[],
): Set<string> {
  const result = new Set<string>();
  for (const n of nodes) {
    if (n.tainted) result.add(n.node_id);
  }
  for (const e of structuralEdges) {
    if (!e.pin_valid) {
      result.add(e.parent_node_id);
      result.add(e.child_node_id);
    }
  }
  return result;
}

// ---------------------------------------------------------------------------
// Time-Scrubber Replay Projection (mirrors src/avgrs/core/projection.py)
// ---------------------------------------------------------------------------

interface UndoEntry {
  txId: string;
  suffix: NodeEvent[];
}

interface ProjectedAtTime {
  exists: boolean;
  baseStage: BaseNodeStage;
  effectiveStage: NodeStage;
  headTxId: string;
  activeTxIds: Set<string>;
  seenTxIds: Set<string>;
  effectivePins: Map<string, string>;
}

function stageOfEvent(ev: NodeEvent): BaseNodeStage {
  if (ev.kind === 'NODE_CREATED') return 'PROPOSAL';
  if (ev.kind === 'NODE_REJECTED') return 'REJECTED';
  if (ev.kind === 'STAGE_ADVANCED') return ev.to_stage;
  if (ev.kind === 'PARENT_REPINNED') return 'ACCEPTED';
  return 'PROPOSAL';
}

function defaultTtlForStage(
  stage: BaseNodeStage,
  direction: DirectionResponse | null,
): number | null {
  if (!direction) return null;
  if (stage === 'PROPOSAL') return direction.stage_ttls.proposal_sec;
  if (stage === 'VERIFIED') return direction.stage_ttls.verified_sec;
  if (stage === 'EVIDENCED') return direction.stage_ttls.evidenced_sec;
  return null;
}

function projectNodeLogAtTime(
  events: NodeEvent[],
  t: number,
  direction: DirectionResponse | null,
): ProjectedAtTime {
  const ordered = events
    .filter((ev) => ev.timestamp <= t)
    .sort((a, b) => a.seq - b.seq);

  const firstEv = ordered[0];
  if (!firstEv) {
    return {
      exists: false,
      baseStage: 'PROPOSAL',
      effectiveStage: 'PROPOSAL',
      headTxId: '',
      activeTxIds: new Set(),
      seenTxIds: new Set(),
      effectivePins: new Map(),
    };
  }

  let active: NodeEvent[] = [firstEv];
  const pending: UndoEntry[] = [];
  let lastRedo: { txId: string; rootTxId: string } | null = null;
  const seenTxIds = new Set<string>([firstEv.tx_id]);

  const firstTtl =
    firstEv.kind === 'NODE_CREATED'
      ? firstEv.stage_ttl_sec ?? defaultTtlForStage('PROPOSAL', direction)
      : defaultTtlForStage('PROPOSAL', direction);
  let stageDeadline: number | null =
    firstTtl !== null ? firstEv.timestamp + firstTtl : null;

  for (let i = 1; i < ordered.length; i++) {
    const ev = ordered[i];
    if (!ev) continue;
    seenTxIds.add(ev.tx_id);

    if (ev.kind === 'STAGE_ADVANCED') {
      active = [...active, ev];
      pending.length = 0;
      lastRedo = null;
      if (ev.to_stage === 'ACCEPTED') {
        stageDeadline = null;
      } else {
        const ttl = ev.stage_ttl_sec ?? defaultTtlForStage(ev.to_stage, direction);
        stageDeadline = ttl !== null ? ev.timestamp + ttl : null;
      }
    } else if (ev.kind === 'NODE_REJECTED' || ev.kind === 'PARENT_REPINNED') {
      active = [...active, ev];
      pending.length = 0;
      lastRedo = null;
      stageDeadline = null;
    } else if (ev.kind === 'TX_VOIDED') {
      let target = ev.target_tx_id;
      const topUndo = pending[pending.length - 1];
      if (topUndo && target === topUndo.txId) {
        pending.pop();
        const rootEvent = topUndo.suffix[0];
        active = [...active, ...topUndo.suffix];
        if (rootEvent) {
          lastRedo = { txId: ev.tx_id, rootTxId: rootEvent.tx_id };
        }
      } else {
        if (lastRedo && target === lastRedo.txId) {
          target = lastRedo.rootTxId;
        }
        const cutIdx = active.findIndex((item) => item.tx_id === target);
        if (cutIdx > 0) {
          pending.push({ txId: ev.tx_id, suffix: active.slice(cutIdx) });
          active = active.slice(0, cutIdx);
          lastRedo = null;
        }
      }
      const restoredHead = active[active.length - 1] ?? firstEv;
      const restoredStage = stageOfEvent(restoredHead);
      if (restoredStage === 'ACCEPTED' || restoredStage === 'REJECTED') {
        stageDeadline = null;
      } else {
        const ttl =
          ev.restored_stage_ttl_sec ?? defaultTtlForStage(restoredStage, direction);
        stageDeadline = ttl !== null ? ev.timestamp + ttl : null;
      }
    }
  }

  const head = active[active.length - 1] ?? firstEv;
  const baseStage = stageOfEvent(head);
  const isActiveStage =
    baseStage === 'PROPOSAL' || baseStage === 'VERIFIED' || baseStage === 'EVIDENCED';
  const effectiveStage: NodeStage =
    isActiveStage && stageDeadline !== null && t >= stageDeadline
      ? 'EXPIRED'
      : baseStage;

  const effectivePins = new Map(
    firstEv.kind === 'NODE_CREATED'
      ? firstEv.parents.map((pin) => [pin.parent_node_id, pin.parent_tx_id] as const)
      : [],
  );
  for (const ev of active) {
    if (ev.kind === 'PARENT_REPINNED') effectivePins.set(ev.parent_node_id, ev.new_parent_tx_id);
  }

  return {
    exists: true,
    baseStage,
    effectiveStage,
    headTxId: head.tx_id,
    activeTxIds: new Set(active.map((ev) => ev.tx_id)),
    seenTxIds,
    effectivePins,
  };
}

/**
 * Reconstructs the DirectionGraph snapshot at timestamp `t` using per-node event
 * logs, including undo/redo waves, transitive TAINTED quarantine propagation,
 * and active/inactive informational edges.
 */
export function replayGraphAtTime(
  liveGraph: DirectionGraphResponse,
  nodeEventsById: Map<string, NodeEvent[]>,
  t: number,
  direction: DirectionResponse | null,
): DirectionGraphResponse {
  const projections = new Map<string, ProjectedAtTime>();
  const existingNodes: GraphNodeSummary[] = [];

  for (const liveNode of liveGraph.nodes) {
    const events = nodeEventsById.get(liveNode.node_id);
    if (events && events.length > 0) {
      const proj = projectNodeLogAtTime(events, t, direction);
      if (proj.exists) {
        projections.set(liveNode.node_id, proj);
        existingNodes.push({
          ...liveNode,
          effective_stage: proj.effectiveStage,
          head_tx_id: proj.headTxId,
          tainted: false,
        });
      }
    } else if (liveNode.created_at <= t) {
      // Fallback when event history is unavailable for a node
      existingNodes.push({ ...liveNode });
    }
  }

  const existingIds = new Set(existingNodes.map((n) => n.node_id));

  // Filter structural edges & evaluate pin validity at time t
  const structuralEdges: StructuralEdgeRecord[] = [];
  const childrenByParent = new Map<string, string[]>();
  const directlyTainted = new Set<string>();

  for (const edge of liveGraph.structural_edges) {
    if (!existingIds.has(edge.parent_node_id) || !existingIds.has(edge.child_node_id)) {
      continue;
    }
    const parentProj = projections.get(edge.parent_node_id);
    const childProj = projections.get(edge.child_node_id);
    const pinTxId = childProj?.effectivePins.get(edge.parent_node_id) ?? edge.parent_tx_id;
    const pinValid = parentProj ? parentProj.activeTxIds.has(pinTxId) : edge.pin_valid;
    structuralEdges.push({
      ...edge,
      parent_tx_id: pinTxId,
      pin_valid: pinValid,
    });
    if (!pinValid) {
      directlyTainted.add(edge.child_node_id);
    }
    const kids = childrenByParent.get(edge.parent_node_id);
    if (kids) {
      kids.push(edge.child_node_id);
    } else {
      childrenByParent.set(edge.parent_node_id, [edge.child_node_id]);
    }
  }

  // Propagate taint transitively downstream
  const taintedIds = new Set<string>(directlyTainted);
  const queue = Array.from(directlyTainted);
  while (queue.length > 0) {
    const cur = queue.shift()!;
    for (const childId of childrenByParent.get(cur) ?? []) {
      if (!taintedIds.has(childId)) {
        taintedIds.add(childId);
        queue.push(childId);
      }
    }
  }

  const finalNodes = existingNodes.map((n) => ({
    ...n,
    tainted: taintedIds.has(n.node_id),
  }));

  // Filter informational edges & evaluate active flag at time t
  const informationalEdges: InformationalEdgeRecord[] = [];
  for (const edge of liveGraph.informational_edges) {
    if (!existingIds.has(edge.source_node_id) || !existingIds.has(edge.target_node_id)) {
      continue;
    }
    const srcProj = projections.get(edge.source_node_id);
    if (srcProj && !srcProj.seenTxIds.has(edge.source_tx_id)) {
      // Edge was created in a transaction after timestamp t
      continue;
    }
    const srcActive = srcProj ? srcProj.activeTxIds.has(edge.source_tx_id) : edge.active;
    const tgtProj = projections.get(edge.target_node_id);
    const tgtActive =
      edge.target_tx_id && tgtProj
        ? tgtProj.activeTxIds.has(edge.target_tx_id)
        : true;
    informationalEdges.push({
      ...edge,
      active: srcActive && tgtActive,
    });
  }

  return {
    direction_id: liveGraph.direction_id,
    generated_at: t,
    nodes: finalNodes,
    structural_edges: structuralEdges,
    informational_edges: informationalEdges,
  };
}
