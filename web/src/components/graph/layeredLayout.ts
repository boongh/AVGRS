import type { GraphNodeSummary, StructuralEdgeRecord } from '../../api/types';
import type { DagLayoutResult, LayoutNode } from './dagLayout';

export const NODE_WIDTH = 228;
export const NODE_HEIGHT = 86;
export const CANVAS_PAD = 48;
const PITCH = NODE_WIDTH + 104;
const ROW_GAP = 30;
const COMPONENT_GAP = 82;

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

interface Vertex {
  // A vertex without a card reserves a narrow lane for a long edge.
  node?: GraphNodeSummary;
  rank: number;
  row: number;
  y: number;
  parents: Vertex[];
  children: Vertex[];
}

interface Route {
  from: Vertex;
  to: Vertex;
  lanes: Vertex[];
}

export interface LayeredGeometry {
  routes: Map<string, Route>;
  columns: Map<number, LayoutNode[]>;
}

const edgeKey = (a: string, b: string) => JSON.stringify([a, b]);
const mean = (vs: Vertex[], field: 'row' | 'y') =>
  vs.reduce((sum, v) => sum + v[field], 0) / vs.length;

function vertex(rank: number, node?: GraphNodeSummary): Vertex {
  return { node, rank, row: 0, y: 0, parents: [], children: [] };
}

// Count inversions per pair of columns. Insert all children of one parent
// together so a shared endpoint never counts as a crossing.
function crossings(columns: Vertex[][]) {
  let count = 0;
  for (let i = 1; i < columns.length; i++) {
    const tree = new Uint32Array(columns[i]!.length + 1);
    let seen = 0;
    for (const { children } of columns[i - 1]!) {
      for (const child of children) {
        count += seen;
        for (let j = child.row + 1; j > 0; j -= j & -j) count -= tree[j]!;
      }
      for (const child of children) {
        seen++;
        for (let j = child.row + 1; j < tree.length; j += j & -j) tree[j]!++;
      }
    }
  }
  return count;
}

function orderLayers(columns: Vertex[][]) {
  const index = (col: Vertex[]) => col.forEach((v, i) => { v.row = i; });
  columns.forEach(index);
  let best = columns.map(col => col.slice());
  let score = crossings(columns);
  for (let pass = 0; pass < 8 && score > 0; pass++) {
    // A fork can trap a short branch between its descendants. Restart
    // once from the least connected vertices, retaining the better result.
    if (pass === 4) {
      const degree = (v: Vertex) => v.parents.length + v.children.length;
      for (const col of columns) {
        col.sort((a, b) => degree(a) - degree(b));
        index(col);
      }
    }
    const forward = pass % 2 === 0;
    for (const col of forward ? columns : columns.slice().reverse()) {
      const weights = new Map<Vertex, number>();
      for (const v of col) {
        const adjacent = forward ? v.parents : v.children;
        weights.set(v, adjacent.length ? mean(adjacent, 'row') : v.row);
      }
      col.sort((a, b) => weights.get(a)! - weights.get(b)! || a.row - b.row);
      index(col);
    }
    const candidate = crossings(columns);
    if (candidate < score) {
      best = columns.map(col => col.slice());
      score = candidate;
    }
  }
  best.forEach(index);
  return best;
}

function separation(a: Vertex, b: Vertex) {
  if (!a.node || !b.node) return a.node || b.node ? NODE_HEIGHT / 2 + 24 : 16;
  const siblings = a.parents.some(parent => b.parents.includes(parent));
  return NODE_HEIGHT + ROW_GAP + (siblings ? 0 : 22);
}

type Positions = ReadonlyMap<string, { x: number; y: number }>;

// Move towards adjacent layers, pooling overlapping runs into a single
// block. Previously visible cards anchor their runs during live appends.
function align(col: Vertex[], forward: boolean, previous?: Positions) {
  const blocks: { start: number; weight: number; offset: number }[] = [];
  let distance = 0;
  col.forEach((v, i) => {
    if (i) distance += separation(col[i - 1]!, v);
    const fixed = v.node && previous?.get(v.node.node_id);
    const adjacent = forward ? v.parents : v.children;
    const target = fixed ? fixed.y + NODE_HEIGHT / 2 :
      adjacent.length ? mean(adjacent, 'y') : v.y;
    v.y = distance;
    const block = { start: i, weight: fixed ? 1000 : 1, offset: target - distance };
    while (blocks.length && blocks.at(-1)!.offset > block.offset) {
      const left = blocks.pop()!;
      block.start = left.start;
      block.offset = (left.weight * left.offset + block.weight * block.offset) /
        (left.weight + block.weight);
      block.weight += left.weight;
    }
    blocks.push(block);
  });
  for (let i = 0; i < blocks.length; i++) {
    const block = blocks[i]!;
    const end = blocks[i + 1]?.start ?? col.length;
    for (let j = block.start; j < end; j++) col[j]!.y += block.offset;
  }
}

/** Structural components occupy separate bands. A cross-lineage merge
 * joins its parents' bands, while a citation never affects placement. */
export function computeLayeredLayout(
  nodes: GraphNodeSummary[],
  edges: StructuralEdgeRecord[],
  previous?: Positions,
): DagLayoutResult {
  const depth = computeStructuralDepths(nodes, edges);
  const sorted = nodes.slice().sort((a, b) =>
    a.created_at - b.created_at || a.node_id.localeCompare(b.node_id));
  const real = new Map(sorted.map(n => [n.node_id, vertex(depth.get(n.node_id)!, n)]));
  const routes = new Map<string, Route>();
  const columns = new Map<number, LayoutNode[]>();
  const nodeMap = new Map<string, LayoutNode>();
  let maxRank = 0;
  let right = 0;
  let bottom = 0;

  // Bound expansion on graphs with many edges spanning the entire depth.
  let budget = 16 * (nodes.length + edges.length);
  for (const edge of edges.slice().sort((a, b) =>
    a.parent_node_id.localeCompare(b.parent_node_id) ||
    a.child_node_id.localeCompare(b.child_node_id))) {
    const from = real.get(edge.parent_node_id);
    const to = real.get(edge.child_node_id);
    if (!from || !to || from.rank >= to.rank) continue;
    const key = edgeKey(edge.parent_node_id, edge.child_node_id);
    if (routes.has(key)) continue;
    const lanes: Vertex[] = [];
    routes.set(key, { from, to, lanes });
    if (to.rank - from.rank - 1 > budget) continue;
    let last = from;
    for (let rank = from.rank + 1; rank < to.rank; rank++) {
      const lane = vertex(rank);
      lanes.push(lane);
      last.children.push(lane);
      lane.parents.push(last);
      last = lane;
      budget--;
    }
    last.children.push(to);
    to.parents.push(last);
  }

  function place(v: Vertex, column: number) {
    if (!v.node) return;
    const card = {
      node: v.node, rank: v.rank, row: v.row,
      x: CANVAS_PAD + column * PITCH, y: v.y - NODE_HEIGHT / 2,
      width: NODE_WIDTH, height: NODE_HEIGHT,
    };
    nodeMap.set(v.node.node_id, card);
    const stack = columns.get(column) ?? [];
    stack.push(card);
    columns.set(column, stack);
    maxRank = Math.max(maxRank, v.rank);
    right = Math.max(right, card.x + NODE_WIDTH);
    bottom = Math.max(bottom, card.y + NODE_HEIGHT);
  }

  const visited = new Set<Vertex>();
  const singletons: Vertex[] = [];
  let top = CANVAS_PAD;
  for (const root of real.values()) {
    if (visited.has(root)) continue;
    if (!root.parents.length && !root.children.length && root.rank === 0) {
      singletons.push(root);
      continue;
    }
    const component = [root];
    visited.add(root);
    const layers: Vertex[][] = [];
    for (const v of component) {
      (layers[v.rank] ??= []).push(v);
      for (const neighbor of [...v.parents, ...v.children]) {
        if (visited.has(neighbor)) continue;
        visited.add(neighbor);
        component.push(neighbor);
      }
    }
    const prior = (v: Vertex) => v.node && previous?.get(v.node.node_id);
    const ordered = orderLayers(layers.filter(Boolean).map(col => {
      col.sort((a, b) => (prior(a)?.y ?? Infinity) - (prior(b)?.y ?? Infinity));
      col.forEach((v, i) => {
        v.y = top + NODE_HEIGHT / 2 + i * (NODE_HEIGHT + ROW_GAP);
      });
      return col;
    }));
    for (let pass = 0; pass < 3; pass++) {
      for (const col of ordered) align(col, true, previous);
      for (let i = ordered.length - 1; i >= 0; i--) align(ordered[i]!, false, previous);
    }
    let min = Infinity;
    for (const v of component) min = Math.min(min, v.y - (v.node ? NODE_HEIGHT / 2 : 8));
    const shift = component.some(prior) ? Math.max(0, top - min) : top - min;
    for (const v of component) {
      v.y = Math.round(v.y + shift);
      place(v, v.rank);
      bottom = Math.max(bottom, v.y + 8);
      v.children.sort((a, b) => a.row - b.row);
      v.parents.sort((a, b) => a.row - b.row);
    }
    top = bottom + COMPONENT_GAP;
  }

  // Unconnected proposals share a compact shelf below the lineages.
  const perRow = Math.max(4, maxRank + 1, Math.ceil(Math.sqrt(singletons.length)));
  singletons.forEach((v, i) => {
    v.row = Math.floor(i / perRow);
    v.y = top + NODE_HEIGHT / 2 + v.row * (NODE_HEIGHT + ROW_GAP);
    place(v, i % perRow);
  });
  // Component traversal order can differ from final vertical order.
  // The overlay searches each column for a free lane from top to bottom.
  for (const col of columns.values()) col.sort((a, b) => a.y - b.y);
  return {
    nodes: [...nodeMap.values()], nodeMap, maxRank, layered: { columns, routes },
    width: Math.max(640, right + CANVAS_PAD),
    height: Math.max(360, bottom + CANVAS_PAD),
  };
}

function port(neighbors: Vertex[], other: Vertex) {
  const i = neighbors.indexOf(other);
  if (i < 0) return 0;
  return (i - (neighbors.length - 1) / 2) * Math.min(20, 56 / neighbors.length);
}

// Curvature is confined to the empty gutter between columns. Each virtual
// vertex contributes a horizontal segment across its entire card column.
function bend(x: number, y: number, endX: number, endY: number) {
  const dx = (endX - x) * 0.46;
  return ` C ${x + dx} ${y}, ${endX - dx} ${endY}, ${endX} ${endY}`;
}

export function routeStructuralEdge(src: LayoutNode, tgt: LayoutNode, layout: DagLayoutResult) {
  const route = layout.layered?.routes.get(edgeKey(src.node.node_id, tgt.node.node_id));
  const lanes = route?.lanes ?? [];
  let x = src.x + NODE_WIDTH;
  let y = src.y + NODE_HEIGHT / 2;
  const endX = tgt.x;
  let endY = tgt.y + NODE_HEIGHT / 2;
  if (route) {
    const { from, to } = route;
    y += port(from.children, lanes[0] ?? to);
    endY += port(to.parents, lanes.at(-1) ?? from);
  }
  let path = `M ${x} ${y}`;
  if (tgt.rank - src.rank > lanes.length + 1) {
    // Oversized spans bypass the columns via the outer margin.
    return path + ` h 24 V 16 H ${endX - 24} V ${endY} H ${endX}`;
  }
  for (const lane of lanes) {
    const left = CANVAS_PAD + lane.rank * PITCH;
    path += bend(x, y, left, lane.y);
    x = left + NODE_WIDTH;
    y = lane.y;
    path += ` H ${x}`;
  }
  return path + bend(x, y, endX, endY);
}

function clearLane(column: LayoutNode[], ideal: number) {
  let best = -Infinity;
  for (const card of column) {
    const above = card.y - 18;
    const below = card.y + NODE_HEIGHT + 14;
    if (ideal <= above) break;
    if (ideal >= below) continue;
    if (above >= best && ideal - above < below - ideal) return above;
    best = below;
  }
  return Math.max(best, ideal);
}

/** Route the optional overlay through existing whitespace, including
 * reverse and same-column references, without moving any cards. */
export function routeInformationalEdge(
  src: LayoutNode, tgt: LayoutNode, layout: DagLayoutResult, offset = 0,
) {
  const start = Math.round((src.x - CANVAS_PAD) / PITCH);
  const end = Math.round((tgt.x - CANVAS_PAD) / PITCH);
  const dy = Math.max(-30, Math.min(30, offset));
  let y = src.y + NODE_HEIGHT / 2 + dy;
  const endY = tgt.y + NODE_HEIGHT / 2 + dy;
  if (start === end) {
    const sign = endY > y ? 1 : -1;
    const x = src.x + (sign > 0 ? NODE_WIDTH : 0);
    const finish = tgt.x + (sign > 0 ? NODE_WIDTH : 0);
    const gutter = x + sign * (34 + dy / 2);
    const turn = sign * 8;
    const path = `M ${x} ${y} H ${gutter - turn} Q ${gutter} ${y}, ${gutter} ${y + turn} V ${endY - turn} Q ${gutter} ${endY}, ${gutter - turn} ${endY} H ${finish}`;
    return { path, labelX: gutter, labelY: (y + endY) / 2, labelAngle: -90 };
  }

  const sign = Math.sign(end - start);
  let x = src.x + (sign > 0 ? NODE_WIDTH : 0);
  const endX = tgt.x + (sign > 0 ? 0 : NODE_WIDTH);
  let path = `M ${x} ${y}`;
  let labelX = (x + endX) / 2;
  let labelY = (y + endY) / 2;
  for (let i = start + sign; i !== end; i += sign) {
    const left = CANVAS_PAD + i * PITCH;
    const near = left + (sign > 0 ? 0 : NODE_WIDTH);
    const ideal = y + (endY - y) / (Math.abs(end - i) + 1);
    const lane = clearLane(layout.layered?.columns.get(i) ?? [], ideal);
    path += bend(x, y, near, lane);
    x = near + sign * NODE_WIDTH;
    y = lane;
    path += ` H ${x}`;
    if (i === Math.floor((start + end) / 2)) {
      labelX = left + NODE_WIDTH / 2;
      labelY = y;
    }
  }
  return { path: path + bend(x, y, endX, endY), labelX, labelY, labelAngle: 0 };
}
