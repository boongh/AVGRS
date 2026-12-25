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

const NETWORK_PAD_X = 28;
const NETWORK_PAD_Y = 24;
const COLLISION_W = NODE_WIDTH + NETWORK_PAD_X;
const COLLISION_H = NODE_HEIGHT + NETWORK_PAD_Y;
const TARGET_STRUCT_DIST = NODE_WIDTH + 95;
const TARGET_INFO_DIST = NODE_WIDTH + 115;

export type GraphLayoutMode = 'network' | 'layered';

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

export interface DagLayoutOptions {
  mode?: GraphLayoutMode;
  previousPositions?: Map<string, { x: number; y: number }>;
  informationalEdges?: InformationalEdgeRecord[];
}

export interface RectBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface RectBorderSegment {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  midX: number;
  midY: number;
  angleDeg: number;
  length: number;
}

/**
 * Deterministic 32-bit FNV-1a hash for seeded placement without external deps.
 */
function fnv1a32(input: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

/**
 * Deterministic Mulberry32 PRNG returning values in [0, 1).
 */
function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/**
 * Computes a straight line segment connecting the borders of two rectangular
 * cards along their center-to-center ray (or a parallel line shifted by
 * `offset` pixels perpendicularly so parallel edges never overlap).
 *
 * `padding` leaves a small gap outside the card border (default 2px) so
 * arrowheads kiss the card border cleanly without overlapping border stroke.
 */
export function computeRectBorderSegment(
  source: RectBox,
  target: RectBox,
  offset = 0,
  padding = 2,
): RectBorderSegment {
  const sx = source.x + source.width / 2;
  const sy = source.y + source.height / 2;
  const tx = target.x + target.width / 2;
  const ty = target.y + target.height / 2;

  const dx = tx - sx;
  const dy = ty - sy;
  const dist = Math.hypot(dx, dy);

  if (dist < 1e-4) {
    return {
      x1: sx,
      y1: sy,
      x2: tx,
      y2: ty,
      midX: sx,
      midY: sy,
      angleDeg: 0,
      length: 0,
    };
  }

  const ux = dx / dist;
  const uy = dy / dist;
  // Unit perpendicular vector (90deg CCW)
  const px = -uy;
  const py = ux;

  const intersectBorder = (
    cx: number,
    cy: number,
    w: number,
    h: number,
    rx: number,
    ry: number,
  ): { x: number; y: number } => {
    const hw = w / 2 + padding;
    const hh = h / 2 + padding;
    // Clamp parallel offset inside 85% of the rectangle half-extents
    const ox = Math.max(-hw * 0.85, Math.min(hw * 0.85, offset * px));
    const oy = Math.max(-hh * 0.85, Math.min(hh * 0.85, offset * py));

    let txExit = Number.POSITIVE_INFINITY;
    if (rx > 1e-6) {
      txExit = (hw - ox) / rx;
    } else if (rx < -1e-6) {
      txExit = (-hw - ox) / rx;
    }

    let tyExit = Number.POSITIVE_INFINITY;
    if (ry > 1e-6) {
      tyExit = (hh - oy) / ry;
    } else if (ry < -1e-6) {
      tyExit = (-hh - oy) / ry;
    }

    const tExit = Math.max(0, Math.min(txExit, tyExit));
    return {
      x: cx + ox + rx * tExit,
      y: cy + oy + ry * tExit,
    };
  };

  let p1 = intersectBorder(sx, sy, source.width, source.height, ux, uy);
  let p2 = intersectBorder(tx, ty, target.width, target.height, -ux, -uy);

  // Guard against inverted segments if cards were manually dragged into overlap
  const segDx = p2.x - p1.x;
  const segDy = p2.y - p1.y;
  if (segDx * ux + segDy * uy < 0) {
    const mx = (sx + tx) / 2 + offset * px;
    const my = (sy + ty) / 2 + offset * py;
    p1 = { x: mx, y: my };
    p2 = { x: mx, y: my };
  }

  const finalDx = p2.x - p1.x;
  const finalDy = p2.y - p1.y;
  const length = Math.hypot(finalDx, finalDy);

  return {
    x1: p1.x,
    y1: p1.y,
    x2: p2.x,
    y2: p2.y,
    midX: (p1.x + p2.x) / 2,
    midY: (p1.y + p2.y) / 2,
    angleDeg: (Math.atan2(finalDy, finalDx) * 180) / Math.PI,
    length,
  };
}

export function routeInformationalEdge(source: LayoutNode, target: LayoutNode) {
  if (source.rank === target.rank) {
    // Keep links between stacked cards in the gutter so the full path stays visible.
    const direction = Math.sign(target.y - source.y) || 1;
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
export function computeLayeredLayout(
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
 * Deterministic, seeded 2D force-directed network layout with rectangle-aware
 * AABB collision resolution, widescreen (~16:9) aspect gravity, and optional
 * warm-start settling from previous positions.
 */
export function computeNetworkLayout(
  nodes: GraphNodeSummary[],
  structuralEdges: StructuralEdgeRecord[],
  options?: Omit<DagLayoutOptions, 'mode'>,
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
  let maxRank = 0;
  for (const d of depths.values()) {
    if (d > maxRank) maxRank = d;
  }

  // Deterministic ordering by created_at then node_id
  const ordered = [...nodes].sort(
    (a, b) => a.created_at - b.created_at || a.node_id.localeCompare(b.node_id),
  );
  const n = ordered.length;

  if (n === 1) {
    const only = ordered[0]!;
    const ln: LayoutNode = {
      node: only,
      rank: depths.get(only.node_id) ?? 0,
      row: 0,
      x: CANVAS_PAD,
      y: CANVAS_PAD,
      width: NODE_WIDTH,
      height: NODE_HEIGHT,
    };
    return {
      nodes: [ln],
      nodeMap: new Map([[only.node_id, ln]]),
      width: Math.max(640, CANVAS_PAD * 2 + NODE_WIDTH),
      height: Math.max(360, CANVAS_PAD * 2 + NODE_HEIGHT),
      maxRank,
    };
  }

  const indexById = new Map<string, number>();
  for (let i = 0; i < n; i++) {
    indexById.set(ordered[i]!.node_id, i);
  }

  // Build deduplicated undirected spring edge lists & adjacency for components
  const structPairs: Array<[number, number]> = [];
  const structPairKeys = new Set<string>();
  const adj: number[][] = Array.from({ length: n }, () => []);

  for (const e of structuralEdges) {
    const u = indexById.get(e.parent_node_id);
    const v = indexById.get(e.child_node_id);
    if (u === undefined || v === undefined || u === v) continue;
    const key = u < v ? `${u}|${v}` : `${v}|${u}`;
    if (structPairKeys.has(key)) continue;
    structPairKeys.add(key);
    structPairs.push([u, v]);
    adj[u]!.push(v);
    adj[v]!.push(u);
  }

  const infoPairs: Array<[number, number]> = [];
  const infoPairKeys = new Set<string>();
  for (const e of options?.informationalEdges ?? []) {
    if (!e.active) continue;
    const u = indexById.get(e.source_node_id);
    const v = indexById.get(e.target_node_id);
    if (u === undefined || v === undefined || u === v) continue;
    const key = u < v ? `${u}|${v}` : `${v}|${u}`;
    if (structPairKeys.has(key) || infoPairKeys.has(key)) continue;
    infoPairKeys.add(key);
    infoPairs.push([u, v]);
    adj[u]!.push(v);
    adj[v]!.push(u);
  }

  // Connected components (for stronger inter-component repulsion and balanced cold seeding)
  const compId = new Int32Array(n).fill(-1);
  const components: number[][] = [];
  for (let i = 0; i < n; i++) {
    if (compId[i] !== -1) continue;
    const cid = components.length;
    const members: number[] = [];
    const queue: number[] = [i];
    compId[i] = cid;
    let qIdx = 0;
    while (qIdx < queue.length) {
      const cur = queue[qIdx++]!;
      members.push(cur);
      for (const nb of adj[cur]!) {
        if (compId[nb] === -1) {
          compId[nb] = cid;
          queue.push(nb);
        }
      }
    }
    components.push(members);
  }

  // Track center coordinates (cx, cy) for every node
  const cx = new Float64Array(n);
  const cy = new Float64Array(n);
  const prevPositions = options?.previousPositions;
  const hasPrev = new Uint8Array(n);
  let matchedPrevCount = 0;

  if (prevPositions && prevPositions.size > 0) {
    let sumX = 0;
    let sumY = 0;
    for (let i = 0; i < n; i++) {
      const p = prevPositions.get(ordered[i]!.node_id);
      if (p) {
        cx[i] = p.x + NODE_WIDTH / 2;
        cy[i] = p.y + NODE_HEIGHT / 2;
        hasPrev[i] = 1;
        sumX += cx[i]!;
        sumY += cy[i]!;
        matchedPrevCount += 1;
      }
    }
    // Re-center known nodes around origin so gravity acts symmetrically
    if (matchedPrevCount > 0) {
      const meanX = sumX / matchedPrevCount;
      const meanY = sumY / matchedPrevCount;
      for (let i = 0; i < n; i++) {
        if (hasPrev[i]) {
          cx[i] = cx[i]! - meanX;
          cy[i] = cy[i]! - meanY;
        }
      }
    }
  }

  if (matchedPrevCount === 0) {
    // Cold start: arrange components across a balanced ~16:9 grid, and spread
    // members inside each component along a gentle 2D arc/constellation.
    const numComps = components.length;
    const gridCols = Math.max(1, Math.ceil(Math.sqrt(numComps * 1.55)));
    const gridRows = Math.ceil(numComps / gridCols);
    const cellW = COLLISION_W + 90;
    const cellH = COLLISION_H + 80;

    for (let c = 0; c < numComps; c++) {
      const members = components[c]!;
      const col = c % gridCols;
      const row = Math.floor(c / gridCols);
      const baseX = (col - (gridCols - 1) / 2) * cellW;
      const baseY = (row - (gridRows - 1) / 2) * cellH;

      if (members.length === 1) {
        const idx = members[0]!;
        const rand = mulberry32(fnv1a32(ordered[idx]!.node_id));
        cx[idx] = baseX + (rand() - 0.5) * 28;
        cy[idx] = baseY + (rand() - 0.5) * 18;
      } else {
        // Sort members by structural depth then creation order
        const sortedMembers = [...members].sort((ia, ib) => {
          const da = depths.get(ordered[ia]!.node_id) ?? 0;
          const db = depths.get(ordered[ib]!.node_id) ?? 0;
          return da - db || ia - ib;
        });

        // Place along a golden-angle / meandering 2D curve to avoid 1D chains
        const goldenAngle = 2.399963229728653;
        for (let k = 0; k < sortedMembers.length; k++) {
          const idx = sortedMembers[k]!;
          const rand = mulberry32(fnv1a32(ordered[idx]!.node_id));
          const depth = depths.get(ordered[idx]!.node_id) ?? 0;
          const radius = k === 0 ? 0 : Math.sqrt(k) * (TARGET_STRUCT_DIST * 0.58);
          const angle = k * goldenAngle + depth * 0.35 + (rand() - 0.5) * 0.25;
          cx[idx] = baseX + Math.cos(angle) * radius * 1.28;
          cy[idx] = baseY + Math.sin(angle) * radius * 0.78;
        }
      }
    }
  } else if (matchedPrevCount < n) {
    // Partial warm start: seed newly added nodes near placed neighbors or outer ring
    let maxRadius = TARGET_STRUCT_DIST;
    for (let i = 0; i < n; i++) {
      if (hasPrev[i]) {
        const r = Math.hypot(cx[i]!, cy[i]!);
        if (r > maxRadius) maxRadius = r;
      }
    }

    for (let i = 0; i < n; i++) {
      if (hasPrev[i]) continue;
      const rand = mulberry32(fnv1a32(ordered[i]!.node_id));
      const angle = rand() * Math.PI * 2;
      let nbX = 0;
      let nbY = 0;
      let nbCount = 0;
      for (const nb of adj[i]!) {
        if (hasPrev[nb]) {
          nbX += cx[nb]!;
          nbY += cy[nb]!;
          nbCount += 1;
        }
      }
      if (nbCount > 0) {
        cx[i] = nbX / nbCount + Math.cos(angle) * TARGET_STRUCT_DIST * 0.9;
        cy[i] = nbY / nbCount + Math.sin(angle) * TARGET_STRUCT_DIST * 0.65;
      } else {
        const r = maxRadius + COLLISION_W * 0.55;
        cx[i] = Math.cos(angle) * r * 1.2;
        cy[i] = Math.sin(angle) * r * 0.75;
      }
    }
  }

  // Force simulation parameters
  const isFullWarm = matchedPrevCount === n;
  const isPartialWarm = matchedPrevCount > 0 && matchedPrevCount < n;
  const baseIterations = n > 120 ? 140 : 210;
  const iterations = isFullWarm ? 36 : isPartialWarm ? 72 : baseIterations;

  const K_SPRING = 0.068;
  const K_INFO_SPRING = 0.016;
  const K_REPULSION = 54000;
  const INTER_COMP_REP_MULT = 1.38;
  const GRAVITY_X = 0.0042;
  const GRAVITY_Y = GRAVITY_X * 1.62; // ~16:9 widescreen aspect bias

  const fx = new Float64Array(n);
  const fy = new Float64Array(n);
  const vx = new Float64Array(n);
  const vy = new Float64Array(n);

  const initialMaxStep = isFullWarm ? 10 : isPartialWarm ? 26 : 56;
  const damping = 0.82;

  const resolveCollisions = (marginExtra: number): boolean => {
    let anyOverlap = false;
    const minW = COLLISION_W + marginExtra;
    const minH = COLLISION_H + marginExtra;
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        let dx = cx[j]! - cx[i]!;
        let dy = cy[j]! - cy[i]!;
        if (Math.abs(dx) < 1e-4 && Math.abs(dy) < 1e-4) {
          const angle = ((i * 31 + j * 17) % 360) * (Math.PI / 180);
          dx = Math.cos(angle) * 1.5;
          dy = Math.sin(angle) * 1.5;
        }
        const overlapX = minW - Math.abs(dx);
        const overlapY = minH - Math.abs(dy);
        if (overlapX > 0 && overlapY > 0) {
          anyOverlap = true;
          // Push apart along the axis requiring smaller relative displacement
          if (overlapX < overlapY) {
            const push = (overlapX * 0.5) * (dx >= 0 ? 1 : -1);
            cx[i] = cx[i]! - push;
            cx[j] = cx[j]! + push;
          } else {
            const push = (overlapY * 0.5) * (dy >= 0 ? 1 : -1);
            cy[i] = cy[i]! - push;
            cy[j] = cy[j]! + push;
          }
        }
      }
    }
    return anyOverlap;
  };

  for (let iter = 0; iter < iterations; iter++) {
    fx.fill(0);
    fy.fill(0);

    // 1. Inverse-square repulsion between all node pairs
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        let dx = cx[j]! - cx[i]!;
        let dy = cy[j]! - cy[i]!;
        const distSq = Math.max(dx * dx + dy * dy, 64);
        const dist = Math.sqrt(distSq);
        if (dist < 1e-4) {
          dx = 1;
          dy = 0;
        }
        const sameComp = compId[i] === compId[j];
        const rep =
          (K_REPULSION * (sameComp ? 1 : INTER_COMP_REP_MULT)) / distSq;
        const rx = (dx / dist) * rep;
        const ry = (dy / dist) * rep;
        fx[i] = fx[i]! - rx;
        fy[i] = fy[i]! - ry;
        fx[j] = fx[j]! + rx;
        fy[j] = fy[j]! + ry;
      }
    }

    // 2. Structural edge attraction/restoration springs
    for (let eIdx = 0; eIdx < structPairs.length; eIdx++) {
      const [u, v] = structPairs[eIdx]!;
      const dx = cx[v]! - cx[u]!;
      const dy = cy[v]! - cy[u]!;
      const dist = Math.max(1, Math.hypot(dx, dy));
      const force = K_SPRING * (dist - TARGET_STRUCT_DIST);
      const sx = (dx / dist) * force;
      const sy = (dy / dist) * force;
      fx[u] = fx[u]! + sx;
      fy[u] = fy[u]! + sy;
      fx[v] = fx[v]! - sx;
      fy[v] = fy[v]! - sy;
    }

    // 3. Lighter springs on active informational edges
    for (let eIdx = 0; eIdx < infoPairs.length; eIdx++) {
      const [u, v] = infoPairs[eIdx]!;
      const dx = cx[v]! - cx[u]!;
      const dy = cy[v]! - cy[u]!;
      const dist = Math.max(1, Math.hypot(dx, dy));
      const force = K_INFO_SPRING * (dist - TARGET_INFO_DIST);
      const sx = (dx / dist) * force;
      const sy = (dy / dist) * force;
      fx[u] = fx[u]! + sx;
      fy[u] = fy[u]! + sy;
      fx[v] = fx[v]! - sx;
      fy[v] = fy[v]! - sy;
    }

    // 4. Aspect-ratio gentle gravity toward (0, 0)
    for (let i = 0; i < n; i++) {
      fx[i] = fx[i]! - cx[i]! * GRAVITY_X;
      fy[i] = fy[i]! - cy[i]! * GRAVITY_Y;
    }

    // 5. Integrate velocities with cooling step cap
    const progress = iter / Math.max(1, iterations - 1);
    const maxStep = initialMaxStep * (1 - 0.85 * progress);
    for (let i = 0; i < n; i++) {
      let nvx = (vx[i]! + fx[i]!) * damping;
      let nvy = (vy[i]! + fy[i]!) * damping;
      const mag = Math.hypot(nvx, nvy);
      if (mag > maxStep) {
        const s = maxStep / mag;
        nvx *= s;
        nvy *= s;
      }
      vx[i] = nvx;
      vy[i] = nvy;
      cx[i] = cx[i]! + nvx;
      cy[i] = cy[i]! + nvy;
    }

    // 6. Iterative AABB rectangle collision resolution
    resolveCollisions(0);
  }

  // Final cleanup passes so rectangular node cards never overlap
  for (let pass = 0; pass < 24; pass++) {
    const hadOverlap = resolveCollisions(0.5);
    if (!hadOverlap) break;
  }

  // Normalize coordinates so minX = CANVAS_PAD and minY = CANVAS_PAD
  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;

  for (let i = 0; i < n; i++) {
    const left = cx[i]! - NODE_WIDTH / 2;
    const top = cy[i]! - NODE_HEIGHT / 2;
    if (left < minX) minX = left;
    if (top < minY) minY = top;
    if (left + NODE_WIDTH > maxX) maxX = left + NODE_WIDTH;
    if (top + NODE_HEIGHT > maxY) maxY = top + NODE_HEIGHT;
  }

  const shiftX = CANVAS_PAD - minX;
  const shiftY = CANVAS_PAD - minY;

  const layoutNodes: LayoutNode[] = [];
  const nodeMap = new Map<string, LayoutNode>();

  for (let i = 0; i < n; i++) {
    const node = ordered[i]!;
    const x = Math.round((cx[i]! - NODE_WIDTH / 2 + shiftX) * 10) / 10;
    const y = Math.round((cy[i]! - NODE_HEIGHT / 2 + shiftY) * 10) / 10;
    const ln: LayoutNode = {
      node,
      rank: depths.get(node.node_id) ?? 0,
      row: i,
      x,
      y,
      width: NODE_WIDTH,
      height: NODE_HEIGHT,
    };
    layoutNodes.push(ln);
    nodeMap.set(node.node_id, ln);
  }

  const width = Math.max(640, Math.ceil(maxX - minX + CANVAS_PAD * 2));
  const height = Math.max(360, Math.ceil(maxY - minY + CANVAS_PAD * 2));

  return {
    nodes: layoutNodes,
    nodeMap,
    width,
    height,
    maxRank,
  };
}

/**
 * Computes graph layout in either 2D force-directed `'network'` mode (default)
 * or left-to-right topological `'layered'` mode.
 */
export function computeDagLayout(
  nodes: GraphNodeSummary[],
  structuralEdges: StructuralEdgeRecord[],
  options?: DagLayoutOptions,
): DagLayoutResult {
  const mode: GraphLayoutMode = options?.mode ?? 'network';
  if (mode === 'layered') {
    return computeLayeredLayout(nodes, structuralEdges);
  }
  return computeNetworkLayout(nodes, structuralEdges, options);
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
