import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Eye,
  EyeOff,
  Maximize2,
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
  computeTaintedSubtreeIds,
  NODE_HEIGHT,
  NODE_WIDTH,
  routeInformationalEdge,
} from './dagLayout';
import { formatMetricValue, shortId } from './formatters';

export interface DagCanvasProps {
  graph: DirectionGraphResponse;
  selectedNodeId: string | null;
  primaryMetricName: string | null;
  defaultMaxLeases: number;
  replayMode?: boolean;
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

const MIN_SCALE = 0.3;
const MAX_SCALE = 2.2;

export function DagCanvas({
  graph,
  selectedNodeId,
  primaryMetricName,
  defaultMaxLeases,
  replayMode = false,
  onSelectNode,
  onInspectNode,
}: DagCanvasProps) {
  const [showInfoEdges, setShowInfoEdges] = useState(true);
  const [highlightTainted, setHighlightTainted] = useState(false);
  const [highlightContested, setHighlightContested] = useState(false);
  const [hoveredInfoEdgeIdx, setHoveredInfoEdgeIdx] = useState<number | null>(null);

  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [transform, setTransform] = useState({ x: 24, y: 24, scale: 1 });
  const [dragging, setDragging] = useState(false);
  const dragStartRef = useRef<{
    clientX: number;
    clientY: number;
    originX: number;
    originY: number;
    moved: boolean;
  } | null>(null);
  const fittedDirectionRef = useRef<string | null>(null);

  const layout = useMemo(
    () => computeDagLayout(graph.nodes, graph.structural_edges),
    [graph.nodes, graph.structural_edges],
  );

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

  const fitToView = useCallback(() => {
    const el = viewportRef.current;
    if (!el || layout.nodes.length === 0) {
      setTransform({ x: 24, y: 24, scale: 1 });
      return;
    }
    const vw = el.clientWidth || 900;
    const vh = el.clientHeight || 520;
    const scaleX = (vw - 32) / layout.width;
    const scaleY = (vh - 32) / layout.height;
    const scale = Math.max(MIN_SCALE, Math.min(1.05, Math.min(scaleX, scaleY)));
    const x = Math.round((vw - layout.width * scale) / 2);
    const y = Math.round((vh - layout.height * scale) / 2);
    setTransform({ x, y, scale });
  }, [layout.height, layout.nodes.length, layout.width]);

  // Fit on initial mount or direction switch
  useEffect(() => {
    if (fittedDirectionRef.current !== graph.direction_id && layout.nodes.length > 0) {
      fittedDirectionRef.current = graph.direction_id;
      fitToView();
    }
  }, [fitToView, graph.direction_id, layout.nodes.length]);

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
    // Allow node clicks to bubble normally without capturing pointer immediately
    if ((e.target as HTMLElement).closest('[data-dag-node="true"]')) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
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
    if (dragStartRef.current) {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
      dragStartRef.current = null;
      setDragging(false);
    }
  };

  const highlightActive = highlightTainted || highlightContested;
  const activeSelectionId =
    selectedNodeId !== null && layout.nodeMap.has(selectedNodeId) ? selectedNodeId : null;
  const isIncidentEdge = (sourceId: string, targetId: string): boolean =>
    activeSelectionId === sourceId || activeSelectionId === targetId;

  const isNodeHighlighted = (nodeId: string): boolean => {
    if (!highlightActive) return true;
    if (highlightTainted && taintedSubtreeIds.has(nodeId)) return true;
    if (highlightContested && contestedNodeIds.has(nodeId)) return true;
    return false;
  };

  const taintedCount = graph.nodes.filter((n) => n.tainted).length;
  const contestedCount = contestedNodeIds.size;

  return (
    <div>
      <div className="dag-toolbar">
        <div className="toolbar-group">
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
            <span>Informational edges ({graph.informational_edges.length})</span>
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
            <span>{graph.nodes.length} nodes</span>
            <span>{graph.structural_edges.length} structural</span>
            {replayMode ? (
              <span className="badge badge-tainted">Replay snapshot</span>
            ) : null}
          </div>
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

      {graph.nodes.length === 0 ? (
        <div className="empty-state" style={{ minHeight: 320, justifyContent: 'center' }}>
          <h3 className="empty-state-title">
            {replayMode ? 'No nodes existed at this timestamp' : 'No nodes in this direction yet'}
          </h3>
          <p className="empty-state-body">
            {replayMode
              ? 'Scrub forward along the timeline to observe proposals entering the graph.'
              : 'Submitted hypothesis nodes, lineage edges, and stage transitions will appear here live.'}
          </p>
        </div>
      ) : (
        <div
          ref={viewportRef}
          className={`dag-viewport ${dragging ? 'dragging' : ''}`}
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
              <marker
                id="arrow-structural"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="7"
                markerHeight="6"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-structural)" />
              </marker>
              <marker
                id="arrow-broken"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="7"
                markerHeight="6"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--taint-stroke)" />
              </marker>
              <marker
                id="arrow-info-revises"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="6"
                markerHeight="5"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-revises)" />
              </marker>
              <marker
                id="arrow-info-ported"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="6"
                markerHeight="5"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-ported)" />
              </marker>
              <marker
                id="arrow-info-supports"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="6"
                markerHeight="5"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-supports)" />
              </marker>
              <marker
                id="arrow-info-contradicts"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="6"
                markerHeight="5"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-contradicts)" />
              </marker>
              <marker
                id="arrow-info-inactive"
                viewBox="0 0 10 8"
                refX="9"
                refY="4"
                markerWidth="6"
                markerHeight="5"
                orient="auto"
              >
                <path d="M 0 1 L 9 4 L 0 7 z" fill="var(--edge-inactive)" />
              </marker>
            </defs>

            <rect width="100%" height="100%" fill="url(#dag-dot-grid)" />

            <g
              transform={`translate(${transform.x}, ${transform.y}) scale(${transform.scale})`}
            >
              {/* Structural edges (solid, or amber dashed when pin_valid === false) */}
              {graph.structural_edges.map((edge, idx) => {
                const src = layout.nodeMap.get(edge.parent_node_id);
                const tgt = layout.nodeMap.get(edge.child_node_id);
                if (!src || !tgt) return null;

                const x1 = src.x + NODE_WIDTH;
                const y1 = src.y + NODE_HEIGHT / 2;
                const x2 = tgt.x;
                const y2 = tgt.y + NODE_HEIGHT / 2;
                const dx = Math.max(40, Math.abs(x2 - x1) * 0.45);
                const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

                const incident = isIncidentEdge(edge.parent_node_id, edge.child_node_id);
                const dimmed =
                  activeSelectionId !== null ||
                  !(isNodeHighlighted(edge.parent_node_id) &&
                    isNodeHighlighted(edge.child_node_id));
                const stroke = edge.pin_valid ? 'var(--edge-structural)' : 'var(--taint-stroke)';
                const strokeWidth = edge.pin_valid ? 1.75 : 2;

                return (
                  <path
                    key={`struct-${edge.parent_node_id}-${edge.child_node_id}-${idx}`}
                    d={d}
                    fill="none"
                    stroke={stroke}
                    strokeWidth={incident ? 3 : strokeWidth}
                    strokeDasharray={edge.pin_valid ? undefined : '5 3'}
                    markerEnd={
                      edge.pin_valid ? 'url(#arrow-structural)' : 'url(#arrow-broken)'
                    }
                    opacity={incident ? 1 : dimmed ? 0.2 : 0.92}
                  />
                );
              })}

              {/* Informational edges (dashed, semantic hue, dimmed when active === false) */}
              {showInfoEdges
                ? graph.informational_edges.map((edge, idx) => {
                    const src = layout.nodeMap.get(edge.source_node_id);
                    const tgt = layout.nodeMap.get(edge.target_node_id);
                    if (!src || !tgt) return null;

                    const { path, labelX, labelY, labelAngle } = routeInformationalEdge(src, tgt);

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
                    const incident = isIncidentEdge(edge.source_node_id, edge.target_node_id);
                    const dimmed =
                      activeSelectionId !== null ||
                      !isNodeHighlighted(edge.source_node_id) ||
                      !isNodeHighlighted(edge.target_node_id);
                    const isHovered = hoveredInfoEdgeIdx === idx;
                    const showLabel =
                      isHovered ||
                      (graph.informational_edges.length <= 6 && (activeSelectionId === null || incident));

                    return (
                      <g
                        key={`info-${edge.edge_id ?? idx}`}
                        opacity={incident ? 1 : dimmed ? 0.14 : baseOpacity}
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
                          <g transform={`translate(${labelX}, ${labelY}) rotate(${labelAngle})`}>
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
              {layout.nodes.map(({ node, x, y }) => {
                const st = STAGE_STYLE[node.effective_stage];
                const isSelected = activeSelectionId === node.node_id;
                const toggleSelection = () => onSelectNode(isSelected ? null : node.node_id);
                const highlighted = isSelected || isNodeHighlighted(node.node_id);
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
                    className="dag-node-group"
                    transform={`translate(${x}, ${y})`}
                    opacity={highlighted ? 1 : 0.25}
                    tabIndex={0}
                    role="button"
                    aria-pressed={isSelected}
                    aria-label={`Select node ${node.node_id}, stage ${st.label}${
                      node.tainted ? ', tainted' : ''
                    }`}
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleSelection();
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

                    {/* Bottom metadata row: metric or head_tx_id on left, lease pill / tainted badge on right */}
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
            ['PROPOSAL', 'VERIFIED', 'EVIDENCED', 'ACCEPTED', 'REJECTED', 'EXPIRED'] as NodeStage[]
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
