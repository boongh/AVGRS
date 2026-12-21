import { useMemo, useState } from 'react';
import { ArrowDown, ArrowUp } from 'lucide-react';
import type {
  DirectionGraphResponse,
  DirectionResponse,
  MetricOrder,
  NodeSummary,
} from '../../api/types';
import { StageBadge } from '../StageBadge';
import { computeStructuralDepths } from './dagLayout';
import { formatMetricValue, formatShortTime, shortId } from './formatters';

export interface MetricChartProps {
  direction: DirectionResponse;
  graph: DirectionGraphResponse | null;
  frontierNodes: NodeSummary[];
  frontierLoading: boolean;
  sortBy: string | null;
  sortOrder: MetricOrder;
  excludeTainted: boolean;
  excludeDisputed: boolean;
  onChangeSortBy: (metricName: string) => void;
  onToggleOrder: () => void;
  onToggleExcludeTainted: (next: boolean) => void;
  onToggleExcludeDisputed: (next: boolean) => void;
  onSelectNode: (nodeId: string) => void;
}

type XAxisMode = 'time' | 'depth';

interface PlotPoint {
  nodeId: string;
  xVal: number;
  yVal: number;
  accepted: boolean;
  tainted: boolean;
  stage: string;
  createdAt: number;
  depth: number;
}

export function MetricChart({
  direction,
  graph,
  frontierNodes,
  frontierLoading,
  sortBy,
  sortOrder,
  excludeTainted,
  excludeDisputed,
  onChangeSortBy,
  onToggleOrder,
  onToggleExcludeTainted,
  onToggleExcludeDisputed,
  onSelectNode,
}: MetricChartProps) {
  const metricNames = useMemo(
    () => Object.keys(direction.indexed_metrics),
    [direction.indexed_metrics],
  );
  const activeMetric =
    sortBy && metricNames.includes(sortBy) ? sortBy : (metricNames[0] ?? null);
  const activeSpec = activeMetric ? direction.indexed_metrics[activeMetric] : null;

  const [xAxisMode, setXAxisMode] = useState<XAxisMode>('time');
  const [hoveredPoint, setHoveredPoint] = useState<PlotPoint | null>(null);

  const depths = useMemo(() => {
    if (!graph) return new Map<string, number>();
    return computeStructuralDepths(graph.nodes, graph.structural_edges);
  }, [graph]);

  const plotPoints = useMemo<PlotPoint[]>(() => {
    if (!activeMetric || !graph) return [];
    const pts: PlotPoint[] = [];
    for (const n of graph.nodes) {
      const y = n.metrics[activeMetric];
      if (typeof y !== 'number' || !Number.isFinite(y)) continue;
      const d = depths.get(n.node_id) ?? 0;
      pts.push({
        nodeId: n.node_id,
        xVal: xAxisMode === 'time' ? n.created_at : d,
        yVal: y,
        accepted: n.effective_stage === 'ACCEPTED' && !n.tainted,
        tainted: n.tainted,
        stage: n.effective_stage,
        createdAt: n.created_at,
        depth: d,
      });
    }
    pts.sort((a, b) => a.xVal - b.xVal || a.createdAt - b.createdAt);
    return pts;
  }, [activeMetric, depths, graph, xAxisMode]);

  // Running-best envelope over eligible accepted non-tainted nodes
  const envelopePoints = useMemo<PlotPoint[]>(() => {
    const eligible = plotPoints.filter((p) => p.accepted);
    if (eligible.length === 0) return [];
    const higherIsBetter = (activeSpec?.order ?? 'desc') === 'desc';
    const out: PlotPoint[] = [];
    let best = higherIsBetter ? -Infinity : Infinity;
    for (const pt of eligible) {
      if (
        (higherIsBetter && pt.yVal >= best) ||
        (!higherIsBetter && pt.yVal <= best)
      ) {
        best = pt.yVal;
        out.push(pt);
      }
    }
    return out;
  }, [activeSpec?.order, plotPoints]);

  const hasMetrics = metricNames.length > 0;

  // Chart SVG coordinates
  const W = 520;
  const H = 260;
  const PAD = { top: 20, right: 20, bottom: 38, left: 56 };
  const plotW = W - PAD.left - PAD.right;
  const plotH = H - PAD.top - PAD.bottom;

  const chartGeometry = useMemo(() => {
    const firstPt = plotPoints[0];
    if (!firstPt) return null;
    let minX = firstPt.xVal;
    let maxX = firstPt.xVal;
    let minY = firstPt.yVal;
    let maxY = firstPt.yVal;
    for (const p of plotPoints) {
      if (p.xVal < minX) minX = p.xVal;
      if (p.xVal > maxX) maxX = p.xVal;
      if (p.yVal < minY) minY = p.yVal;
      if (p.yVal > maxY) maxY = p.yVal;
    }
    if (minX === maxX) {
      minX -= 1;
      maxX += 1;
    }
    if (minY === maxY) {
      const pad = Math.abs(minY) > 0 ? Math.abs(minY) * 0.1 : 0.5;
      minY -= pad;
      maxY += pad;
    } else {
      const padY = (maxY - minY) * 0.08;
      minY -= padY;
      maxY += padY;
    }

    const scaleX = (v: number) => PAD.left + ((v - minX) / (maxX - minX)) * plotW;
    const scaleY = (v: number) => PAD.top + plotH - ((v - minY) / (maxY - minY)) * plotH;

    const yTicks = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
      const value = minY + frac * (maxY - minY);
      return { value, y: scaleY(value) };
    });

    const xTicks =
      xAxisMode === 'depth'
        ? Array.from(new Set(plotPoints.map((p) => p.depth)))
            .sort((a, b) => a - b)
            .slice(0, 6)
            .map((d) => ({ label: `D${d}`, x: scaleX(d) }))
        : [0, 0.5, 1].map((frac) => {
            const ts = minX + frac * (maxX - minX);
            return { label: formatShortTime(ts), x: scaleX(ts) };
          });

    return { scaleX, scaleY, yTicks, xTicks };
  }, [PAD.left, PAD.top, plotH, plotPoints, plotW, xAxisMode]);

  return (
    <div className={hasMetrics ? 'frontier-split' : 'frontier-single'}>
      {/* Ranked Frontier Table */}
      <div className="panel">
        <div className="panel-header" style={{ flexWrap: 'wrap' }}>
          <div>
            <h2 className="panel-title">Eligible parent frontier</h2>
            <p className="panel-subtitle">
              Accepted, non-tainted nodes eligible for structural lineage extension
            </p>
          </div>
          <div className="toolbar-group">
            {hasMetrics ? (
              <>
                <select
                  className="select select-sm mono"
                  style={{ width: 'auto' }}
                  aria-label="Sort frontier by metric"
                  value={activeMetric ?? ''}
                  onChange={(e) => onChangeSortBy(e.target.value)}
                >
                  {metricNames.map((m) => (
                    <option key={m} value={m}>
                      {m} ({direction.indexed_metrics[m]?.aggregation ?? 'median'})
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={onToggleOrder}
                  title={`Sort order: ${sortOrder}`}
                >
                  {sortOrder === 'desc' ? (
                    <ArrowDown size={14} strokeWidth={1.5} />
                  ) : (
                    <ArrowUp size={14} strokeWidth={1.5} />
                  )}
                  <span className="mono">{sortOrder}</span>
                </button>
              </>
            ) : null}

            <label
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 6,
                fontSize: 12.5,
                color: 'var(--text-secondary)',
                cursor: 'pointer',
              }}
            >
              <input
                type="checkbox"
                checked={excludeTainted}
                onChange={(e) => onToggleExcludeTainted(e.target.checked)}
              />
              <span>Exclude tainted</span>
            </label>
            <label
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 6,
                fontSize: 12.5,
                color: 'var(--text-secondary)',
                cursor: 'pointer',
              }}
            >
              <input
                type="checkbox"
                checked={excludeDisputed}
                onChange={(e) => onToggleExcludeDisputed(e.target.checked)}
              />
              <span>Exclude disputed</span>
            </label>
          </div>
        </div>

        {frontierLoading ? (
          <div className="empty-state">
            <p className="empty-state-body">Loading frontier ranking</p>
          </div>
        ) : frontierNodes.length === 0 ? (
          <div className="empty-state">
            <h3 className="empty-state-title">No eligible frontier parents</h3>
            <p className="empty-state-body">
              Nodes appear here once they pass acceptance review and remain untainted.
            </p>
          </div>
        ) : (
          <div className="panel-scroll" tabIndex={0} role="region" aria-label="Eligible parent frontier rows">
            <table className="data-table">
              <thead>
                <tr>
                  <th className="num">Rank</th>
                  <th>Node</th>
                  <th>Lineage</th>
                  <th>Status</th>
                  {metricNames.map((m) => (
                    <th key={m} className="num">
                      {m}
                    </th>
                  ))}
                  <th>Author</th>
                  <th className="num">Created</th>
                </tr>
              </thead>
              <tbody>
                {frontierNodes.map((node, index) => (
                  <tr
                    key={node.node_id}
                    className="clickable"
                    onClick={() => onSelectNode(node.node_id)}
                  >
                    <td className="num text-muted">{index + 1}</td>
                    <td>
                      <button
                        type="button"
                        className="link-btn"
                        onClick={(e) => {
                          e.stopPropagation();
                          onSelectNode(node.node_id);
                        }}
                      >
                        {shortId(node.node_id, 20)}
                      </button>
                    </td>
                    <td className="mono text-secondary" style={{ fontSize: 12 }}>
                      {node.lineage_kind}
                    </td>
                    <td>
                      <StageBadge
                        stage={node.effective_stage}
                        tainted={node.tainted}
                      />
                    </td>
                    {metricNames.map((m) => (
                      <td
                        key={m}
                        className="num"
                        style={
                          m === activeMetric
                            ? { fontWeight: 600, color: 'var(--accent)' }
                            : undefined
                        }
                      >
                        {formatMetricValue(node.metrics[m])}
                      </td>
                    ))}
                    <td className="mono text-secondary" style={{ fontSize: 12 }}>
                      {shortId(node.created_by, 14)}
                    </td>
                    <td className="num text-muted" style={{ fontSize: 12 }}>
                      {formatShortTime(node.created_at)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Metric Trend SVG Chart (only when indexed_metrics is non-empty) */}
      {hasMetrics && activeMetric ? (
        <div className="panel">
          <div className="panel-header">
            <div>
              <h2 className="panel-title">Metric progression</h2>
              <p className="panel-subtitle mono">
                {activeMetric} ({activeSpec?.order === 'asc' ? 'lower is better' : 'higher is better'})
              </p>
            </div>
            <div className="segmented" role="tablist" aria-label="Chart X axis">
              <button
                type="button"
                role="tab"
                aria-selected={xAxisMode === 'time'}
                className={`segmented-btn ${xAxisMode === 'time' ? 'active' : ''}`}
                onClick={() => setXAxisMode('time')}
              >
                Time
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={xAxisMode === 'depth'}
                className={`segmented-btn ${xAxisMode === 'depth' ? 'active' : ''}`}
                onClick={() => setXAxisMode('depth')}
              >
                Depth
              </button>
            </div>
          </div>

          <div className="panel-body-compact">
            {plotPoints.length === 0 || !chartGeometry ? (
              <div className="empty-state" style={{ padding: '40px 16px' }}>
                <p className="empty-state-body">
                  No nodes have recorded values for {activeMetric} yet.
                </p>
              </div>
            ) : (
              <div className="metric-chart-wrap">
                <svg
                  viewBox={`0 0 ${W} ${H}`}
                  style={{ width: '100%', height: 'auto', display: 'block' }}
                  role="img"
                  aria-label={`${activeMetric} trend chart`}
                >
                  {/* Horizontal muted grid lines + Y labels */}
                  {chartGeometry.yTicks.map((tick, idx) => (
                    <g key={idx}>
                      <line
                        x1={PAD.left}
                        x2={W - PAD.right}
                        y1={tick.y}
                        y2={tick.y}
                        stroke="var(--border-subtle)"
                        strokeWidth={1}
                      />
                      <text
                        x={PAD.left - 8}
                        y={tick.y + 4}
                        textAnchor="end"
                        fontSize={10.5}
                        fontFamily="var(--font-mono)"
                        fill="var(--text-muted)"
                      >
                        {formatMetricValue(tick.value)}
                      </text>
                    </g>
                  ))}

                  {/* X-axis baseline + ticks */}
                  <line
                    x1={PAD.left}
                    x2={W - PAD.right}
                    y1={PAD.top + plotH}
                    y2={PAD.top + plotH}
                    stroke="var(--border-default)"
                    strokeWidth={1}
                  />
                  {chartGeometry.xTicks.map((tick, idx) => (
                    <text
                      key={idx}
                      x={tick.x}
                      y={H - 12}
                      textAnchor="middle"
                      fontSize={10.5}
                      fontFamily="var(--font-mono)"
                      fill="var(--text-muted)"
                    >
                      {tick.label}
                    </text>
                  ))}

                  {/* Running-best frontier line */}
                  {envelopePoints.length > 1 ? (
                    <polyline
                      fill="none"
                      stroke="var(--accent)"
                      strokeWidth={2}
                      strokeLinejoin="round"
                      strokeLinecap="round"
                      points={envelopePoints
                        .map(
                          (p) =>
                            `${chartGeometry.scaleX(p.xVal)},${chartGeometry.scaleY(p.yVal)}`,
                        )
                        .join(' ')}
                    />
                  ) : null}

                  {/* Scatter points */}
                  {plotPoints.map((pt) => {
                    const cx = chartGeometry.scaleX(pt.xVal);
                    const cy = chartGeometry.scaleY(pt.yVal);
                    const isHovered = hoveredPoint?.nodeId === pt.nodeId;
                    const fill = pt.tainted
                      ? 'var(--taint-stroke)'
                      : pt.accepted
                        ? 'var(--accent)'
                        : 'var(--text-muted)';
                    return (
                      <circle
                        key={pt.nodeId}
                        cx={cx}
                        cy={cy}
                        r={isHovered ? 6 : pt.accepted ? 4.5 : 3.5}
                        fill={fill}
                        stroke="var(--bg-surface)"
                        strokeWidth={1.5}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={() => setHoveredPoint(pt)}
                        onMouseLeave={() => setHoveredPoint(null)}
                        onClick={() => onSelectNode(pt.nodeId)}
                      />
                    );
                  })}
                </svg>

                {hoveredPoint ? (
                  <div
                    className="metric-tooltip"
                    style={{ right: 12, top: 8 }}
                  >
                    <div className="mono" style={{ fontWeight: 500 }}>
                      {shortId(hoveredPoint.nodeId, 20)}
                    </div>
                    <div className="mono text-secondary">
                      {activeMetric}: {formatMetricValue(hoveredPoint.yVal)}
                    </div>
                    <div className="text-muted" style={{ fontSize: 11.5 }}>
                      {hoveredPoint.stage}
                      {hoveredPoint.tainted ? ' (Tainted)' : ''} | Depth {hoveredPoint.depth}
                    </div>
                  </div>
                ) : null}

                <div
                  className="legend-group"
                  style={{
                    marginTop: 8,
                    fontSize: 11.5,
                    color: 'var(--text-muted)',
                  }}
                >
                  <span className="legend-item">
                    <span
                      className="stage-dot"
                      style={{ background: 'var(--accent)' }}
                    />
                    <span>Accepted frontier</span>
                  </span>
                  <span className="legend-item">
                    <span
                      className="stage-dot"
                      style={{ background: 'var(--text-muted)' }}
                    />
                    <span>In progress</span>
                  </span>
                  <span className="legend-item">
                    <span
                      className="stage-dot"
                      style={{ background: 'var(--taint-stroke)' }}
                    />
                    <span>Tainted</span>
                  </span>
                </div>
              </div>
            )}
          </div>
        </div>
      ) : null}
    </div>
  );
}
