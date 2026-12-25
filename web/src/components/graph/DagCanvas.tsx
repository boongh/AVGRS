import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import {
  AlertTriangle,
  Eye,
  EyeOff,
  GitBranch,
  Maximize2,
  Network,
  RotateCcw,
  ShieldAlert,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import type {
  DirectionGraphResponse,
  InformationalRelation,
  NodeStage,
} from '../../api/types';
import {
  computeDagLayout,
  computeRectBorderSegment,
  computeTaintedSubtreeIds,
  NODE_HEIGHT,
  NODE_WIDTH,
  routeInformationalEdge,
  type DagLayoutResult,
  type GraphLayoutMode,
  type LayoutNode,
} from './dagLayout';
import { formatMetricValue, shortId } from './formatters';

export type FilterDisplayMode = 'hide' | 'dim';

export interface DagCanvasProps {
  graph: DirectionGraphResponse;
  selectedNodeId: string | null;
  primaryMetricName: string | null;
  defaultMaxLeases: number;
  replayMode?: boolean;
  repinPairs?: Set<string>;
  matchedNodeIds?: Set<string>;
  filterActive?: boolean;
  filterDisplayMode?: FilterDisplayMode;
  filterBar?: ReactNode;
  onSelectNode: (nodeId: string | null) => void;
  onInspectNode: (nodeId: string) => void;
}

const STAGE_STYLE: Record<
  NodeStage,
  { bg: string; fg: string; border: string; label: string }
> = {
  PROPOSAL: {
    bg: 'var(--stage-proposal-bg)',
    fg: 'var(--stage-proposal-fg)',
    border: 'var(--stage-proposal-border)',
    label: 'Proposal',
  },
  VERIFIED: {
    bg: 'var(--stage-verified-bg)',
    fg: 'var(--stage-verified-fg)',
    border: 'var(--stage-verified-border)',
    label: 'Verified',
  },
  EVIDENCED: {
    bg: 'var(--stage-evidenced-bg)',
    fg: 'var(--stage-evidenced-fg)',
    border: 'var(--stage-evidenced-border)',
    label: 'Evidenced',
  },
  ACCEPTED: {
    bg: 'var(--stage-accepted-bg)',
    fg: 'var(--stage-accepted-fg)',
    border: 'var(--stage-accepted-border)',
    label: 'Accepted',
  },
  REJECTED: {
    bg: 'var(--stage-rejected-bg)',
    fg: 'var(--stage-rejected-fg)',
    border: 'var(--stage-rejected-border)',
    label: 'Rejected',
  },
  EXPIRED: {
    bg: 'var(--stage-expired-bg)',
    fg: 'var(--stage-expired-fg)',
    border: 'var(--stage-expired-border)',
    label: 'Expired',
  },
};

const INFO_EDGE_COLOR: Record<InformationalRelation, string> = {
  REVISES: 'var(--edge-revises)',
  PORTED_FROM: 'var(--edge-ported)',
  SUPPORTS: 'var(--edge-supports)',
  CONTRADICTS: 'var(--edge-contradicts)',
};

const ARROW_MARKER_PROPS = {
  viewBox: '0 0 10 8',
  refX: 9,
  refY: 4,
  markerWidth: 8,
  markerHeight: 6,
  markerUnits: 'userSpaceOnUse',
  orient: 'auto',
} as const;

const MIN_SCALE = 0.25;
const MAX_SCALE = 2.2;
const NODE_DRAG_THRESHOLD_PX = 4;

function undirectedPairKey(a: string, b: string): string {
  return a < b ? `${a}|${b}` : `${b}|${a}`;
}

export function DagCanvas({
  graph,
  selectedNodeId,
  primaryMetricName,
  defaultMaxLeases,
  replayMode = false,
  repinPairs,
  matchedNodeIds,
  filterActive = false,
  filterDisplayMode = 'hide',
  filterBar,
  onSelectNode,
  onInspectNode,
}: DagCanvasProps) {
  const [layoutMode, setLayoutMode] = useState<GraphLayoutMode>('network');
  const [showInfoEdges, setShowInfoEdges] = useState(true);
  const [highlightTainted, setHighlightTainted] = useState(false);
  const [highlightContested, setHighlightContested] = useState(false);
  const [hoveredInfoEdgeIdx, setHoveredInfoEdgeIdx] = useState<number | null>(null);

  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [transform, setTransform] = useState({ x: 24, y: 24, scale: 1 });
  const transformScaleRef = useRef(transform.scale);
  transformScaleRef.current = transform.scale;

  const [draggingCanvas, setDraggingCanvas] = useState(false);
  const dragStartRef = useRef<{
    clientX: number;
    clientY: number;
    originX: number;
    originY: number;
    moved: boolean;
  } | null>(null);

  // Manual node drag offsets for the active direction (cleared on direction switch)
  const [manualOffsets, setManualOffsets] = useState<
    Record<string, { dx: number; dy: number }>
  >({});
  const [draggingNodeId, setDraggingNodeId] = useState<string | null>(null);
  const nodeDragRef = useRef<{
    nodeId: string;
    startClientX: number;
    startClientY: number;
    startDx: number;
    startDy: number;
    moved: boolean;
  } | null>(null);
  const suppressNextClickNodeRef = useRef<string | null>(null);
  const activeDragCleanupRef = useRef<(() => void) | null>(null);

  // Warm-start cache per direction for smooth SSE / TimeScrubber / filter transitions
  const prevPositionsByDirRef = useRef<
    Map<string, Map<string, { x: number; y: number }>>
  >(new Map());
  const lastNetworkCacheRef = useRef<{
    dirId: string;
    sig: string;
    width: number;
    height: number;
    maxRank: number;
    ranks: Map<string, { rank: number; row: number; x: number; y: number }>;
  } | null>(null);

  const fittedKeyRef = useRef<string | null>(null);

  // Clear manual node drag offsets when switching directions
  useEffect(() => {
    setManualOffsets({});
    setDraggingNodeId(null);
  }, [graph.direction_id]);

  // Clean up any active window drag listeners on unmount
  useEffect(() => {
    return () => {
      activeDragCleanupRef.current?.();
      activeDragCleanupRef.current = null;
    };
  }, []);

  // Pressing Escape clears selectedNodeId (when not editing a form field)
  useEffect(() => {
    if (selectedNodeId === null) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      const activeEl = document.activeElement;
      if (
        activeEl instanceof HTMLInputElement ||
        activeEl instanceof HTMLTextAreaElement ||
        activeEl instanceof HTMLSelectElement
      ) {
        return;
      }
      onSelectNode(null);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onSelectNode, selectedNodeId]);

  const isFiltering = Boolean(filterActive && matchedNodeIds);
  const isHideMode = isFiltering && filterDisplayMode === 'hide';
  const isDimMode = isFiltering && filterDisplayMode === 'dim';

  const visibleNodes = useMemo(() => {
    if (!isHideMode || !matchedNodeIds) return graph.nodes;
    return graph.nodes.filter((n) => matchedNodeIds.has(n.node_id));
  }, [graph.nodes, isHideMode, matchedNodeIds]);

  const visibleStructuralEdges = useMemo(() => {
    if (!isHideMode || !matchedNodeIds) return graph.structural_edges;
    return graph.structural_edges.filter(
      (e) =>
        matchedNodeIds.has(e.parent_node_id) && matchedNodeIds.has(e.child_node_id),
    );
  }, [graph.structural_edges, isHideMode, matchedNodeIds]);

  const visibleInfoEdges = useMemo(() => {
    if (!isHideMode || !matchedNodeIds) return graph.informational_edges;
    return graph.informational_edges.filter(
      (e) =>
        matchedNodeIds.has(e.source_node_id) && matchedNodeIds.has(e.target_node_id),
    );
  }, [graph.informational_edges, isHideMode, matchedNodeIds]);

  const layout: DagLayoutResult = useMemo(() => {
    if (layoutMode === 'layered') {
      return computeDagLayout(visibleNodes, visibleStructuralEdges, {
        mode: 'layered',
      });
    }

    // Topology signature so stage/metric SSE updates with unchanged topology keep exact coordinates
    const nodeSig = visibleNodes
      .map((n) => n.node_id)
      .sort()
      .join(',');
    const structSig = visibleStructuralEdges
      .map((e) => `${e.parent_node_id}->${e.child_node_id}`)
      .sort()
      .join(',');
    const activeInfoSig = visibleInfoEdges
      .filter((e) => e.active)
      .map((e) => `${e.source_node_id}->${e.target_node_id}`)
      .sort()
      .join(',');
    const sig = `${nodeSig}|${structSig}|${activeInfoSig}`;

    const cached = lastNetworkCacheRef.current;
    if (
      cached &&
      cached.dirId === graph.direction_id &&
      cached.sig === sig &&
      visibleNodes.length > 0
    ) {
      const nodes: LayoutNode[] = [];
      const nodeMap = new Map<string, LayoutNode>();
      let allFound = true;
      for (const n of visibleNodes) {
        const entry = cached.ranks.get(n.node_id);
        if (!entry) {
          allFound = false;
          break;
        }
        const ln: LayoutNode = {
          node: n,
          rank: entry.rank,
          row: entry.row,
          x: entry.x,
          y: entry.y,
          width: NODE_WIDTH,
          height: NODE_HEIGHT,
        };
        nodes.push(ln);
        nodeMap.set(n.node_id, ln);
      }
      if (allFound) {
        return {
          nodes,
          nodeMap,
          width: cached.width,
          height: cached.height,
          maxRank: cached.maxRank,
        };
      }
    }

    let dirPrevMap = prevPositionsByDirRef.current.get(graph.direction_id);
    if (!dirPrevMap) {
      dirPrevMap = new Map();
      prevPositionsByDirRef.current.set(graph.direction_id, dirPrevMap);
    }

    const res = computeDagLayout(visibleNodes, visibleStructuralEdges, {
      mode: 'network',
      previousPositions: dirPrevMap.size > 0 ? dirPrevMap : undefined,
      informationalEdges: visibleInfoEdges,
    });

    const ranks = new Map<string, { rank: number; row: number; x: number; y: number }>();
    for (const ln of res.nodes) {
      dirPrevMap.set(ln.node.node_id, { x: ln.x, y: ln.y });
      ranks.set(ln.node.node_id, {
        rank: ln.rank,
        row: ln.row,
        x: ln.x,
        y: ln.y,
      });
    }
    lastNetworkCacheRef.current = {
      dirId: graph.direction_id,
      sig,
      width: res.width,
      height: res.height,
      maxRank: res.maxRank,
      ranks,
    };

    return res;
  }, [
    graph.direction_id,
    layoutMode,
    visibleInfoEdges,
    visibleNodes,
    visibleStructuralEdges,
  ]);

  // Apply manual drag offsets onto layout positions for rendering nodes and edges
  const positioned = useMemo(() => {
    const hasOffsets = Object.keys(manualOffsets).length > 0;
    if (!hasOffsets) {
      return { nodes: layout.nodes, nodeMap: layout.nodeMap };
    }
    const nodes: LayoutNode[] = [];
    const nodeMap = new Map<string, LayoutNode>();
    for (const ln of layout.nodes) {
      const off = manualOffsets[ln.node.node_id];
      const next: LayoutNode = off
        ? { ...ln, x: ln.x + off.dx, y: ln.y + off.dy }
        : ln;
      nodes.push(next);
      nodeMap.set(next.node.node_id, next);
    }
    return { nodes, nodeMap };
  }, [layout.nodeMap, layout.nodes, manualOffsets]);

  const taintedSubtreeIds = useMemo(
    () => computeTaintedSubtreeIds(graph.nodes, graph.structural_edges),
    [graph.nodes, graph.structural_edges],
  );

  const contestedNodeIds = useMemo(() => {
    const s = new Set<string>();
    for (const n of graph.nodes) {
      if (n.disputes.open_count > 0) s.add(n.node_id);
    }
    return s;
  }, [graph.nodes]);

  const structuralUndirectedPairs = useMemo(() => {
    const s = new Set<string>();
    for (const e of visibleStructuralEdges) {
      s.add(undirectedPairKey(e.parent_node_id, e.child_node_id));
    }
    return s;
  }, [visibleStructuralEdges]);

  // Compute perpendicular pixel offsets for informational edges in network mode
  // so they never overlap a structural edge or sibling informational edge on the same pair.
  const infoEdgeOffsets = useMemo(() => {
    const pairBuckets = new Map<string, number[]>();
    visibleInfoEdges.forEach((edge, idx) => {
      const key = undirectedPairKey(edge.source_node_id, edge.target_node_id);
      const list = pairBuckets.get(key);
      if (list) {
        list.push(idx);
      } else {
        pairBuckets.set(key, [idx]);
      }
    });

    const offsets = new Array<number>(visibleInfoEdges.length).fill(0);
    for (const [key, indices] of pairBuckets.entries()) {
      const hasStruct = structuralUndirectedPairs.has(key);
      indices.forEach((edgeIdx, slot) => {
        const edge = visibleInfoEdges[edgeIdx]!;
        const dirSign = edge.source_node_id < edge.target_node_id ? 1 : -1;
        if (hasStruct) {
          // Alternate +10, -10, +20, -20 around the structural line at offset 0
          const ring = Math.floor(slot / 2) + 1;
          const side = slot % 2 === 0 ? 1 : -1;
          offsets[edgeIdx] = side * ring * 10 * dirSign;
        } else if (indices.length > 1) {
          // Spread multiple info edges symmetrically when no structural edge is present
          const centered = slot - (indices.length - 1) / 2;
          offsets[edgeIdx] = centered * 12 * dirSign;
        }
      });
    }
    return offsets;
  }, [structuralUndirectedPairs, visibleInfoEdges]);

  const hasVisibleRepin = useMemo(() => {
    if (!repinPairs || repinPairs.size === 0) return false;
    return visibleStructuralEdges.some(
      (e) => e.pin_valid && repinPairs.has(`${e.parent_node_id}->${e.child_node_id}`),
    );
  }, [repinPairs, visibleStructuralEdges]);

  const fitToView = useCallback(() => {
    const el = viewportRef.current;
    if (!el || positioned.nodes.length === 0) {
      setTransform({ x: 24, y: 24, scale: 1 });
      return;
    }
    let minX = Number.POSITIVE_INFINITY;
    let minY = Number.POSITIVE_INFINITY;
    let maxX = Number.NEGATIVE_INFINITY;
    let maxY = Number.NEGATIVE_INFINITY;
    for (const ln of positioned.nodes) {
      if (ln.x < minX) minX = ln.x;
      if (ln.y < minY) minY = ln.y;
      if (ln.x + ln.width > maxX) maxX = ln.x + ln.width;
      if (ln.y + ln.height > maxY) maxY = ln.y + ln.height;
    }
    const contentW = Math.max(1, maxX - minX + 96);
    const contentH = Math.max(1, maxY - minY + 96);
    const vw = el.clientWidth || 900;
    const vh = el.clientHeight || 520;
    const scaleX = (vw - 32) / contentW;
    const scaleY = (vh - 32) / contentH;
    const scale = Math.max(MIN_SCALE, Math.min(1.05, Math.min(scaleX, scaleY)));
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    const x = Math.round(vw / 2 - cx * scale);
    const y = Math.round(vh / 2 - cy * scale);
    setTransform({ x, y, scale });
  }, [positioned.nodes]);

  // Fit on initial mount, direction switch, or layout mode toggle
  useEffect(() => {
    const key = `${graph.direction_id}:${layoutMode}`;
    if (fittedKeyRef.current !== key && positioned.nodes.length > 0) {
      fittedKeyRef.current = key;
      fitToView();
    }
  }, [fitToView, graph.direction_id, layoutMode, positioned.nodes.length]);

  const zoomAt = useCallback((factor: number) => {
    const el = viewportRef.current;
    const cx = el ? el.clientWidth / 2 : 450;
    const cy = el ? el.clientHeight / 2 : 260;
    setTransform((prev) => {
      const nextScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, prev.scale * factor));
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: cx - (cx - prev.x) * ratio,
        y: cy - (cy - prev.y) * ratio,
      };
    });
  }, []);

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    e.preventDefault();
    const el = viewportRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const px = e.clientX - rect.left;
    const py = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.12 : 0.89;

    setTransform((prev) => {
      const nextScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, prev.scale * factor));
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: px - (px - prev.x) * ratio,
        y: py - (py - prev.y) * ratio,
      };
    });
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    // Allow node clicks/drags to be handled directly by the node handler
    if ((e.target as HTMLElement).closest('[data-dag-node="true"]')) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    setDraggingCanvas(true);
    dragStartRef.current = {
      clientX: e.clientX,
      clientY: e.clientY,
      originX: transform.x,
      originY: transform.y,
      moved: false,
    };
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const start = dragStartRef.current;
    if (!start) return;
    const dx = e.clientX - start.clientX;
    const dy = e.clientY - start.clientY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
      start.moved = true;
    }
    setTransform((prev) => ({
      ...prev,
      x: start.originX + dx,
      y: start.originY + dy,
    }));
  };

  const handlePointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    const start = dragStartRef.current;
    if (start) {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
      const wasClickOnEmptyCanvas = !start.moved;
      dragStartRef.current = null;
      setDraggingCanvas(false);
      if (wasClickOnEmptyCanvas && selectedNodeId !== null) {
        onSelectNode(null);
      }
    }
  };

  const handleNodePointerDown = (
    e: React.PointerEvent<SVGGElement>,
    nodeId: string,
  ) => {
    if (e.button !== 0) return;
    e.stopPropagation();

    activeDragCleanupRef.current?.();

    const currentOff = manualOffsets[nodeId] ?? { dx: 0, dy: 0 };
    nodeDragRef.current = {
      nodeId,
      startClientX: e.clientX,
      startClientY: e.clientY,
      startDx: currentOff.dx,
      startDy: currentOff.dy,
      moved: false,
    };

    const onWindowPointerMove = (moveEvent: PointerEvent) => {
      const drag = nodeDragRef.current;
      if (!drag) return;
      const dxClient = moveEvent.clientX - drag.startClientX;
      const dyClient = moveEvent.clientY - drag.startClientY;
      if (!drag.moved && Math.hypot(dxClient, dyClient) <= NODE_DRAG_THRESHOLD_PX) {
        return;
      }
      if (!drag.moved) {
        drag.moved = true;
        setDraggingNodeId(drag.nodeId);
      }
      const scale = transformScaleRef.current || 1;
      const nextDx = drag.startDx + dxClient / scale;
      const nextDy = drag.startDy + dyClient / scale;
      setManualOffsets((prev) => ({
        ...prev,
        [drag.nodeId]: { dx: nextDx, dy: nextDy },
      }));
    };

    const finishDrag = () => {
      const drag = nodeDragRef.current;
      if (drag?.moved) {
        suppressNextClickNodeRef.current = drag.nodeId;
        window.setTimeout(() => {
          if (suppressNextClickNodeRef.current === drag.nodeId) {
            suppressNextClickNodeRef.current = null;
          }
        }, 0);
      }
      nodeDragRef.current = null;
      setDraggingNodeId(null);
      cleanup();
    };

    const cleanup = () => {
      window.removeEventListener('pointermove', onWindowPointerMove);
      window.removeEventListener('pointerup', finishDrag);
      window.removeEventListener('pointercancel', finishDrag);
      if (activeDragCleanupRef.current === cleanup) {
        activeDragCleanupRef.current = null;
      }
    };

    activeDragCleanupRef.current = cleanup;
    window.addEventListener('pointermove', onWindowPointerMove);
    window.addEventListener('pointerup', finishDrag);
    window.addEventListener('pointercancel', finishDrag);
  };

  const handleResetLayout = () => {
    setManualOffsets({});
    fittedKeyRef.current = null;
  };

  const hasManualOffsets = Object.keys(manualOffsets).length > 0;
  const highlightActive = highlightTainted || highlightContested;
  const activeSelectionId =
    selectedNodeId !== null && positioned.nodeMap.has(selectedNodeId)
      ? selectedNodeId
      : null;

  const isIncidentEdge = (sourceId: string, targetId: string): boolean =>
    activeSelectionId === sourceId || activeSelectionId === targetId;

  const isNodeHighlighted = (nodeId: string): boolean => {
    if (!highlightActive) return true;
    if (highlightTainted && taintedSubtreeIds.has(nodeId)) return true;
    if (highlightContested && contestedNodeIds.has(nodeId)) return true;
    return false;
  };

  const isNodeFilterMatched = (nodeId: string): boolean =>
    !isDimMode || !matchedNodeIds || matchedNodeIds.has(nodeId);

  const taintedCount = graph.nodes.filter((n) => n.tainted).length;
  const contestedCount = contestedNodeIds.size;
  const filteredEmpty =
    graph.nodes.length > 0 && isHideMode && visibleNodes.length === 0;

  return (
    <div>
      <div className="dag-toolbar">
        <div className="toolbar-group">
          <div className="segmented" role="group" aria-label="Graph layout mode">
            <button
              type="button"
              className={`segmented-btn ${layoutMode === 'network' ? 'active' : ''}`}
              aria-pressed={layoutMode === 'network'}
              onClick={() => setLayoutMode('network')}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
            >
              <Network size={13} strokeWidth={1.5} />
              <span>Network</span>
            </button>
            <button
              type="button"
              className={`segmented-btn ${layoutMode === 'layered' ? 'active' : ''}`}
              aria-pressed={layoutMode === 'layered'}
              onClick={() => setLayoutMode('layered')}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
            >
              <GitBranch size={13} strokeWidth={1.5} />
              <span>Layered</span>
            </button>
          </div>

          <button
            type="button"
            className={`toggle-chip ${showInfoEdges ? 'active' : ''}`}
            onClick={() => setShowInfoEdges((v) => !v)}
          >
            {showInfoEdges ? (
              <Eye size={14} strokeWidth={1.5} />
            ) : (
              <EyeOff size={14} strokeWidth={1.5} />
            )}
            <span>Informational edges ({visibleInfoEdges.length})</span>
          </button>

          <button
            type="button"
            className={`toggle-chip ${highlightTainted ? 'active-warn' : ''}`}
            onClick={() => setHighlightTainted((v) => !v)}
          >
            <ShieldAlert size={14} strokeWidth={1.5} />
            <span>Highlight tainted ({taintedCount})</span>
          </button>

          <button
            type="button"
            className={`toggle-chip ${highlightContested ? 'active-warn' : ''}`}
            onClick={() => setHighlightContested((v) => !v)}
          >
            <AlertTriangle size={14} strokeWidth={1.5} />
            <span>Highlight contested ({contestedCount})</span>
          </button>
        </div>

        <div className="toolbar-group">
          <div className="toolbar-group text-muted mono" style={{ fontSize: 12 }}>
            <span>{visibleNodes.length} nodes</span>
            <span>{visibleStructuralEdges.length} structural</span>
            {replayMode ? (
              <span className="badge badge-tainted">Replay snapshot</span>
            ) : null}
          </div>
          {hasManualOffsets ? (
            <button
              type="button"
              className="btn btn-sm"
              onClick={handleResetLayout}
              title="Reset manually dragged node positions"
            >
              <RotateCcw size={13} strokeWidth={1.5} />
              <span>Reset layout</span>
            </button>
          ) : null}
          <button
            type="button"
            className="btn btn-sm"
            disabled={activeSelectionId === null}
            onClick={() => {
              if (activeSelectionId !== null) onInspectNode(activeSelectionId);
            }}
          >
            Inspect selected node
          </button>
        </div>
      </div>

      {filterBar ?? null}

      {graph.nodes.length === 0 ? (
        <div className="empty-state" style={{ minHeight: 320, justifyContent: 'center' }}>
          <h3 className="empty-state-title">
            {replayMode
              ? 'No nodes existed at this timestamp'
              : 'No nodes in this direction yet'}
          </h3>
          <p className="empty-state-body">
            {replayMode
              ? 'Scrub forward along the timeline to observe proposals entering the graph.'
              : 'Submitted hypothesis nodes, lineage edges, and stage transitions will appear here live.'}
          </p>
        </div>
      ) : filteredEmpty ? (
        <div className="empty-state" style={{ minHeight: 320, justifyContent: 'center' }}>
          <h3 className="empty-state-title">No nodes match the active filters</h3>
          <p className="empty-state-body">
            Adjust stage, condition, metric threshold, or search filters above, or switch
            to Dim mode to keep full graph context visible.
          </p>
        </div>
      ) : (
        <div
          ref={viewportRef}
          className={`dag-viewport ${draggingCanvas ? 'dragging' : ''}`}
          onWheel={handleWheel}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerUp}
        >
          <svg
            className="dag-svg"
            role="group"
            aria-label={`Research graph for ${graph.direction_id}`}
          >
            <defs>
              <pattern
                id="dag-dot-grid"
                width="20"
                height="20"
                patternUnits="userSpaceOnUse"
              >
                <circle cx="1.5" cy="1.5" r="0.9" fill="var(--dot-grid)" />
              </pattern>
              <marker id="arrow-structural" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-structural)" />
              </marker>
              <marker id="arrow-repinned" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--accent)" />
              </marker>
              <marker id="arrow-broken" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--taint-stroke)" />
              </marker>
              <marker id="arrow-info-revises" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-revises)" />
              </marker>
              <marker id="arrow-info-ported" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-ported)" />
              </marker>
              <marker id="arrow-info-supports" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-supports)" />
              </marker>
              <marker id="arrow-info-contradicts" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-contradicts)" />
              </marker>
              <marker id="arrow-info-inactive" {...ARROW_MARKER_PROPS}>
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-inactive)" />
              </marker>
            </defs>

            <rect width="100%" height="100%" fill="url(#dag-dot-grid)" />

            <g
              transform={`translate(${transform.x}, ${transform.y}) scale(${transform.scale})`}
            >
              {/* Structural edges */}
              {visibleStructuralEdges.map((edge, idx) => {
                const src = positioned.nodeMap.get(edge.parent_node_id);
                const tgt = positioned.nodeMap.get(edge.child_node_id);
                if (!src || !tgt) return null;

                const isRepinned = Boolean(
                  edge.pin_valid &&
                    repinPairs?.has(`${edge.parent_node_id}->${edge.child_node_id}`),
                );
                const incident = isIncidentEdge(edge.parent_node_id, edge.child_node_id);
                const filterMatched =
                  isNodeFilterMatched(edge.parent_node_id) &&
                  isNodeFilterMatched(edge.child_node_id);
                const highlightDimmed =
                  activeSelectionId !== null ||
                  !(
                    isNodeHighlighted(edge.parent_node_id) &&
                    isNodeHighlighted(edge.child_node_id)
                  );

                const opacity = !filterMatched
                  ? 0.12
                  : incident
                    ? 1
                    : highlightDimmed
                      ? 0.2
                      : 0.92;

                const stroke = !edge.pin_valid
                  ? 'var(--taint-stroke)'
                  : isRepinned
                    ? 'var(--accent)'
                    : 'var(--edge-structural)';
                const strokeWidth = incident
                  ? 3
                  : !edge.pin_valid
                    ? 2
                    : isRepinned
                      ? 1.85
                      : 1.75;
                const strokeDasharray = !edge.pin_valid
                  ? '5 3'
                  : isRepinned
                    ? '8 3 2 3'
                    : undefined;
                const markerEnd = !edge.pin_valid
                  ? 'url(#arrow-broken)'
                  : isRepinned
                    ? 'url(#arrow-repinned)'
                    : 'url(#arrow-structural)';

                if (layoutMode === 'network') {
                  const seg = computeRectBorderSegment(src, tgt, 0, 2);
                  if (seg.length < 1) return null;
                  return (
                    <line
                      key={`struct-${edge.parent_node_id}-${edge.child_node_id}-${idx}`}
                      x1={seg.x1}
                      y1={seg.y1}
                      x2={seg.x2}
                      y2={seg.y2}
                      stroke={stroke}
                      strokeWidth={strokeWidth}
                      strokeDasharray={strokeDasharray}
                      markerEnd={markerEnd}
                      opacity={opacity}
                    />
                  );
                }

                const x1 = src.x + NODE_WIDTH;
                const y1 = src.y + NODE_HEIGHT / 2;
                const x2 = tgt.x;
                const y2 = tgt.y + NODE_HEIGHT / 2;
                const dx = Math.max(40, Math.abs(x2 - x1) * 0.45);
                const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

                return (
                  <path
                    key={`struct-${edge.parent_node_id}-${edge.child_node_id}-${idx}`}
                    d={d}
                    fill="none"
                    stroke={stroke}
                    strokeWidth={strokeWidth}
                    strokeDasharray={strokeDasharray}
                    markerEnd={markerEnd}
                    opacity={opacity}
                  />
                );
              })}

              {/* Informational edges */}
              {showInfoEdges
                ? visibleInfoEdges.map((edge, idx) => {
                    const src = positioned.nodeMap.get(edge.source_node_id);
                    const tgt = positioned.nodeMap.get(edge.target_node_id);
                    if (!src || !tgt) return null;

                    const color = edge.active
                      ? INFO_EDGE_COLOR[edge.relation]
                      : 'var(--edge-inactive)';
                    const markerMap: Record<InformationalRelation, string> = {
                      REVISES: 'url(#arrow-info-revises)',
                      PORTED_FROM: 'url(#arrow-info-ported)',
                      SUPPORTS: 'url(#arrow-info-supports)',
                      CONTRADICTS: 'url(#arrow-info-contradicts)',
                    };
                    const marker = edge.active
                      ? markerMap[edge.relation]
                      : 'url(#arrow-info-inactive)';

                    const baseOpacity = edge.active ? 0.85 : 0.35;
                    const incident = isIncidentEdge(
                      edge.source_node_id,
                      edge.target_node_id,
                    );
                    const filterMatched =
                      isNodeFilterMatched(edge.source_node_id) &&
                      isNodeFilterMatched(edge.target_node_id);
                    const highlightDimmed =
                      activeSelectionId !== null ||
                      !isNodeHighlighted(edge.source_node_id) ||
                      !isNodeHighlighted(edge.target_node_id);
                    const opacity = !filterMatched
                      ? 0.12
                      : incident
                        ? 1
                        : highlightDimmed
                          ? 0.14
                          : baseOpacity;

                    const isHovered = hoveredInfoEdgeIdx === idx;
                    const showLabel =
                      filterMatched &&
                      (isHovered ||
                        incident ||
                        (visibleInfoEdges.length <= 6 && activeSelectionId === null));

                    if (layoutMode === 'network') {
                      const offset = infoEdgeOffsets[idx] ?? 0;
                      const seg = computeRectBorderSegment(src, tgt, offset, 2);
                      if (seg.length < 1) return null;

                      return (
                        <g
                          key={`info-${edge.edge_id ?? idx}`}
                          opacity={opacity}
                          onMouseEnter={() => setHoveredInfoEdgeIdx(idx)}
                          onMouseLeave={() => setHoveredInfoEdgeIdx(null)}
                        >
                          {/* Wider invisible hit-target for effortless hover */}
                          <line
                            x1={seg.x1}
                            y1={seg.y1}
                            x2={seg.x2}
                            y2={seg.y2}
                            stroke="transparent"
                            strokeWidth={12}
                          />
                          <line
                            x1={seg.x1}
                            y1={seg.y1}
                            x2={seg.x2}
                            y2={seg.y2}
                            stroke={color}
                            strokeWidth={incident ? 2.6 : isHovered ? 2.1 : 1.4}
                            strokeDasharray="6 4"
                            markerEnd={marker}
                          />
                          {showLabel ? (
                            <g transform={`translate(${seg.midX}, ${seg.midY})`}>
                              <rect
                                x={-44}
                                y={-9}
                                width={88}
                                height={18}
                                rx={4}
                                fill="var(--bg-surface)"
                                stroke={color}
                                strokeWidth={1}
                              />
                              <text
                                x={0}
                                y={3.5}
                                textAnchor="middle"
                                fontSize={9.5}
                                fontFamily="var(--font-mono)"
                                fill={color}
                              >
                                {edge.relation}
                              </text>
                            </g>
                          ) : null}
                        </g>
                      );
                    }

                    const { path, labelX, labelY, labelAngle } = routeInformationalEdge(
                      src,
                      tgt,
                    );

                    return (
                      <g
                        key={`info-${edge.edge_id ?? idx}`}
                        opacity={opacity}
                        onMouseEnter={() => setHoveredInfoEdgeIdx(idx)}
                        onMouseLeave={() => setHoveredInfoEdgeIdx(null)}
                      >
                        <path
                          d={path}
                          fill="none"
                          stroke={color}
                          strokeWidth={incident ? 2.8 : isHovered ? 2.2 : 1.4}
                          strokeDasharray="6 4"
                          markerEnd={marker}
                        />
                        {showLabel ? (
                          <g
                            transform={`translate(${labelX}, ${labelY}) rotate(${labelAngle})`}
                          >
                            <rect
                              x={-44}
                              y={-9}
                              width={88}
                              height={18}
                              rx={4}
                              fill="var(--bg-surface)"
                              stroke={color}
                              strokeWidth={1}
                            />
                            <text
                              x={0}
                              y={3.5}
                              textAnchor="middle"
                              fontSize={9.5}
                              fontFamily="var(--font-mono)"
                              fill={color}
                            >
                              {edge.relation}
                            </text>
                          </g>
                        ) : null}
                      </g>
                    );
                  })
                : null}

              {/* DAG Nodes */}
              {positioned.nodes.map(({ node, x, y }) => {
                const st = STAGE_STYLE[node.effective_stage];
                const isSelected = activeSelectionId === node.node_id;
                const toggleSelection = () =>
                  onSelectNode(isSelected ? null : node.node_id);
                const filterMatched = isNodeFilterMatched(node.node_id);
                const highlighted = isSelected || isNodeHighlighted(node.node_id);
                const nodeOpacity = !filterMatched
                  ? isSelected
                    ? 0.85
                    : 0.22
                  : highlighted
                    ? 1
                    : 0.25;

                const maxLeases = node.max_concurrent_leases ?? defaultMaxLeases;
                const activeLeases = node.active_lease_count ?? 0;
                const firstMetricKey = Object.keys(node.metrics)[0];
                const metricVal =
                  primaryMetricName && node.metrics[primaryMetricName] !== undefined
                    ? `${primaryMetricName}: ${formatMetricValue(node.metrics[primaryMetricName])}`
                    : firstMetricKey !== undefined
                      ? `${firstMetricKey}: ${formatMetricValue(node.metrics[firstMetricKey])}`
                      : null;

                return (
                  <g
                    key={node.node_id}
                    data-dag-node="true"
                    className={`dag-node-group ${
                      draggingNodeId === node.node_id ? 'node-dragging' : ''
                    }`}
                    transform={`translate(${x}, ${y})`}
                    opacity={nodeOpacity}
                    tabIndex={0}
                    role="button"
                    aria-pressed={isSelected}
                    aria-label={`Select node ${node.node_id}, stage ${st.label}${
                      node.tainted ? ', tainted' : ''
                    }`}
                    onPointerDown={(e) => handleNodePointerDown(e, node.node_id)}
                    onClick={(e) => {
                      e.stopPropagation();
                      if (suppressNextClickNodeRef.current === node.node_id) {
                        suppressNextClickNodeRef.current = null;
                        return;
                      }
                      if (e.detail <= 1) toggleSelection();
                    }}
                    onDoubleClick={(e) => {
                      e.stopPropagation();
                      onSelectNode(node.node_id);
                      onInspectNode(node.node_id);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        toggleSelection();
                      }
                    }}
                  >
                    {/* Distinct TAINTED quarantine outer ring */}
                    {node.tainted ? (
                      <rect
                        x={-5}
                        y={-5}
                        width={NODE_WIDTH + 10}
                        height={NODE_HEIGHT + 10}
                        rx={12}
                        fill="var(--taint-bg)"
                        fillOpacity={0.55}
                        stroke="var(--taint-stroke)"
                        strokeWidth={2}
                        strokeDasharray="6 3"
                      />
                    ) : null}

                    {/* Selection focus ring */}
                    {isSelected ? (
                      <rect
                        x={-3}
                        y={-3}
                        width={NODE_WIDTH + 6}
                        height={NODE_HEIGHT + 6}
                        rx={10}
                        fill="none"
                        stroke="var(--accent)"
                        strokeWidth={2}
                      />
                    ) : null}

                    {/* Main card surface */}
                    <rect
                      x={0}
                      y={0}
                      width={NODE_WIDTH}
                      height={NODE_HEIGHT}
                      rx={8}
                      fill="var(--bg-surface)"
                      stroke={isSelected ? 'var(--accent)' : st.border}
                      strokeWidth={1.25}
                    />

                    {/* Stage color left stripe */}
                    <rect
                      x={0}
                      y={0}
                      width={5}
                      height={NODE_HEIGHT}
                      rx={2}
                      fill={st.fg}
                    />

                    {/* Top row: stage label pill + lineage kind */}
                    <rect
                      x={14}
                      y={10}
                      width={76}
                      height={18}
                      rx={4}
                      fill={st.bg}
                      stroke={st.border}
                      strokeWidth={0.75}
                    />
                    <text
                      x={52}
                      y={22}
                      textAnchor="middle"
                      fontSize={10.5}
                      fontWeight={500}
                      fontFamily="var(--font-sans)"
                      fill={st.fg}
                    >
                      {st.label}
                    </text>

                    <text
                      x={98}
                      y={22}
                      fontSize={10}
                      fontFamily="var(--font-mono)"
                      fill="var(--text-muted)"
                    >
                      {node.lineage_kind}
                    </text>

                    {/* Open dispute badge (top-right) */}
                    {node.disputes.open_count > 0 ? (
                      <g transform={`translate(${NODE_WIDTH - 48}, 10)`}>
                        <rect
                          x={0}
                          y={0}
                          width={38}
                          height={18}
                          rx={4}
                          fill="var(--danger-bg)"
                          stroke="var(--danger-border)"
                          strokeWidth={0.85}
                        />
                        <text
                          x={19}
                          y={12}
                          textAnchor="middle"
                          fontSize={10}
                          fontWeight={600}
                          fontFamily="var(--font-mono)"
                          fill="var(--danger-fg)"
                        >
                          D:{node.disputes.open_count}
                        </text>
                      </g>
                    ) : null}

                    {/* Node ID */}
                    <text
                      x={14}
                      y={47}
                      fontSize={12.5}
                      fontWeight={500}
                      fontFamily="var(--font-mono)"
                      fill="var(--text-primary)"
                    >
                      {shortId(node.node_id, 24)}
                    </text>

                    {/* Bottom metadata row: metric or head_tx_id on left, lease pill on right */}
                    <text
                      x={14}
                      y={70}
                      fontSize={11}
                      fontFamily="var(--font-mono)"
                      fill="var(--text-secondary)"
                    >
                      {metricVal
                        ? metricVal.length > 20
                          ? `${metricVal.slice(0, 19)}…`
                          : metricVal
                        : shortId(node.head_tx_id, 14)}
                    </text>

                    {/* Active lease pill */}
                    <g transform={`translate(${NODE_WIDTH - 58}, 57)`}>
                      <rect
                        x={0}
                        y={0}
                        width={48}
                        height={18}
                        rx={4}
                        fill={activeLeases > 0 ? 'var(--bg-active)' : 'var(--bg-subtle)'}
                        stroke={
                          activeLeases > 0 ? 'var(--accent-border)' : 'var(--border-subtle)'
                        }
                        strokeWidth={0.75}
                      />
                      <text
                        x={24}
                        y={12}
                        textAnchor="middle"
                        fontSize={10}
                        fontFamily="var(--font-mono)"
                        fill={activeLeases > 0 ? 'var(--accent)' : 'var(--text-muted)'}
                      >
                        L {activeLeases}/{maxLeases}
                      </text>
                    </g>

                    {/* Tainted micro-tag positioned cleanly on top border */}
                    {node.tainted ? (
                      <g transform={`translate(${NODE_WIDTH - 64}, -11)`}>
                        <rect
                          x={0}
                          y={0}
                          width={56}
                          height={16}
                          rx={4}
                          fill="var(--taint-bg)"
                          stroke="var(--taint-stroke)"
                          strokeWidth={1}
                        />
                        <text
                          x={28}
                          y={11}
                          textAnchor="middle"
                          fontSize={9.5}
                          fontWeight={600}
                          fontFamily="var(--font-sans)"
                          fill="var(--taint-fg)"
                        >
                          Tainted
                        </text>
                      </g>
                    ) : null}
                  </g>
                );
              })}
            </g>
          </svg>

          {/* Pan / Zoom controls */}
          <div className="dag-zoom-controls" aria-label="Graph zoom controls">
            <button
              type="button"
              className="btn btn-ghost btn-xs"
              onClick={() => zoomAt(0.84)}
              title="Zoom out"
              aria-label="Zoom out"
            >
              <ZoomOut size={14} strokeWidth={1.5} />
            </button>
            <span className="dag-zoom-readout">{Math.round(transform.scale * 100)}%</span>
            <button
              type="button"
              className="btn btn-ghost btn-xs"
              onClick={() => zoomAt(1.18)}
              title="Zoom in"
              aria-label="Zoom in"
            >
              <ZoomIn size={14} strokeWidth={1.5} />
            </button>
            <button
              type="button"
              className="btn btn-ghost btn-xs"
              onClick={fitToView}
              title="Fit graph to view"
              aria-label="Fit graph to view"
            >
              <Maximize2 size={14} strokeWidth={1.5} />
            </button>
          </div>
        </div>
      )}

      {/* Compact Legend */}
      <div className="dag-legend">
        <div className="legend-group">
          {(
            [
              'PROPOSAL',
              'VERIFIED',
              'EVIDENCED',
              'ACCEPTED',
              'REJECTED',
              'EXPIRED',
            ] as NodeStage[]
          ).map((st) => (
            <span key={st} className="legend-item">
              <span
                className="stage-dot"
                style={{ background: STAGE_STYLE[st].fg }}
              />
              <span>{STAGE_STYLE[st].label}</span>
            </span>
          ))}
          <span className="legend-item">
            <span
              style={{
                width: 12,
                height: 12,
                borderRadius: 3,
                border: '1.5px dashed var(--taint-stroke)',
                background: 'var(--taint-bg)',
                display: 'inline-block',
              }}
            />
            <span>Tainted quarantine</span>
          </span>
        </div>

        <div className="legend-group">
          <span className="legend-item">
            <span
              className="legend-line"
              style={{ background: 'var(--edge-structural)' }}
            />
            <span>Structural</span>
          </span>
          {hasVisibleRepin ? (
            <span className="legend-item">
              <span className="legend-line legend-line-repinned" />
              <span>Re-pinned</span>
            </span>
          ) : null}
          <span className="legend-item">
            <span
              className="legend-line legend-line-dashed"
              style={{ borderColor: 'var(--edge-revises)' }}
            />
            <span>Revises</span>
          </span>
          <span className="legend-item">
            <span
              className="legend-line legend-line-dashed"
              style={{ borderColor: 'var(--edge-supports)' }}
            />
            <span>Supports</span>
          </span>
          <span className="legend-item">
            <span
              className="legend-line legend-line-dashed"
              style={{ borderColor: 'var(--edge-contradicts)' }}
            />
            <span>Contradicts</span>
          </span>
        </div>
      </div>
    </div>
  );
}
