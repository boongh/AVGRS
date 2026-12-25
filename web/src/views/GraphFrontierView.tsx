import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, RefreshCw, RotateCcw, Search } from 'lucide-react';
import { ApiError } from '../api/client';
import type {
  DirectionGraphResponse,
  LineageKind,
  MetricOrder,
  NodeEvent,
  NodeStage,
  NodeSummary,
} from '../api/types';
import { DirectionStatusBadge } from '../components/StageBadge';
import { DagCanvas, type FilterDisplayMode } from '../components/graph/DagCanvas';
import { MetricChart } from '../components/graph/MetricChart';
import { NodeInspectorDrawer } from '../components/graph/NodeInspectorDrawer';
import { TimeScrubber, type TimelineTick } from '../components/graph/TimeScrubber';
import { replayGraphAtTime } from '../components/graph/dagLayout';
import '../components/graph/graph.css';
import { useConnection } from '../state/connection';

const FILTER_STAGES: Array<{ stage: NodeStage; label: string; dotColor: string }> = [
  { stage: 'PROPOSAL', label: 'Proposal', dotColor: 'var(--stage-proposal-fg)' },
  { stage: 'VERIFIED', label: 'Verified', dotColor: 'var(--stage-verified-fg)' },
  { stage: 'EVIDENCED', label: 'Evidenced', dotColor: 'var(--stage-evidenced-fg)' },
  { stage: 'ACCEPTED', label: 'Accepted', dotColor: 'var(--stage-accepted-fg)' },
  { stage: 'REJECTED', label: 'Rejected', dotColor: 'var(--stage-rejected-fg)' },
  { stage: 'EXPIRED', label: 'Expired', dotColor: 'var(--stage-expired-fg)' },
];

type LineageFilter = 'ALL' | LineageKind;
type TaintFilter = 'ALL' | 'UNTAINTED' | 'TAINTED';
type DisputeFilter = 'ALL' | 'CONTESTED' | 'UNDISPUTED';
type MetricFilterOp = 'gte' | 'lte';

function eventLabel(ev: NodeEvent): string {
  if (ev.kind === 'NODE_CREATED') return ev.lineage_kind;
  if (ev.kind === 'STAGE_ADVANCED') return `${ev.from_stage} to ${ev.to_stage}`;
  if (ev.kind === 'NODE_REJECTED') return ev.reason_code;
  if (ev.kind === 'PARENT_REPINNED') return 'Parent re-pinned';
  return `void ${ev.reason_code}`;
}

export function GraphFrontierView() {
  const {
    client,
    directions,
    selectedDirectionId,
    selectDirection,
    focusedNodeId,
    clearFocusedNode,
    subscribeSse,
    clockVersion,
    setActiveView,
  } = useConnection();

  const direction = useMemo(
    () =>
      directions.find((d) => d.direction_id === selectedDirectionId) ??
      directions[0] ??
      null,
    [directions, selectedDirectionId],
  );
  const directionId = direction?.direction_id ?? null;

  const [graph, setGraph] = useState<DirectionGraphResponse | null>(null);
  const [graphLoading, setGraphLoading] = useState(false);
  const [graphError, setGraphError] = useState<string | null>(null);

  const [frontierNodes, setFrontierNodes] = useState<NodeSummary[]>([]);
  const [frontierLoading, setFrontierLoading] = useState(false);
  const [sortBy, setSortBy] = useState<string | null>(null);
  const [sortOrder, setSortOrder] = useState<MetricOrder>('desc');
  const [excludeTainted, setExcludeTainted] = useState(true);
  const [excludeDisputed, setExcludeDisputed] = useState(false);

  // Selected node for NodeInspectorDrawer (synced with external focusedNodeId)
  const [inspectedNodeId, setInspectedNodeId] = useState<string | null>(focusedNodeId);
  const [selectedGraphNodeId, setSelectedGraphNodeId] = useState<string | null>(null);

  // Conditional node display filter state
  const [filterDisplayMode, setFilterDisplayMode] = useState<FilterDisplayMode>('hide');
  const [selectedStages, setSelectedStages] = useState<Set<NodeStage>>(() => new Set());
  const [lineageFilter, setLineageFilter] = useState<LineageFilter>('ALL');
  const [taintFilter, setTaintFilter] = useState<TaintFilter>('ALL');
  const [disputeFilter, setDisputeFilter] = useState<DisputeFilter>('ALL');
  const [activeLeaseOnly, setActiveLeaseOnly] = useState(false);
  const [metricFilterKey, setMetricFilterKey] = useState<string>('');
  const [metricFilterOp, setMetricFilterOp] = useState<MetricFilterOp>('gte');
  const [metricFilterValue, setMetricFilterValue] = useState('');
  const [searchQuery, setSearchQuery] = useState('');

  // Time-scrubber replay state
  const [nodeEventsById, setNodeEventsById] = useState<Map<string, NodeEvent[]>>(
    () => new Map(),
  );
  const [timelineTicks, setTimelineTicks] = useState<TimelineTick[]>([]);
  const [timelineLoading, setTimelineLoading] = useState(false);
  const [isReplaying, setIsReplaying] = useState(false);
  const [replayIndex, setReplayIndex] = useState(0);

  const metricKeys = useMemo(
    () => (direction ? Object.keys(direction.indexed_metrics) : []),
    [direction],
  );

  // Keep sortBy, default order, and metric filter key aligned when switching directions
  useEffect(() => {
    if (!direction) {
      setSortBy(null);
      setMetricFilterKey('');
      return;
    }
    const keys = Object.keys(direction.indexed_metrics);
    const first = keys[0];
    if (!first) {
      setSortBy(null);
      setMetricFilterKey('');
      return;
    }
    setSortBy((prev) => {
      if (prev && keys.includes(prev)) return prev;
      const spec = direction.indexed_metrics[first];
      if (spec) setSortOrder(spec.order);
      return first;
    });
    setMetricFilterKey((prev) => (prev && keys.includes(prev) ? prev : first));
  }, [direction]);

  // Respond to external focusNodeId navigation (from ExternalRefs/Disputes/Leases/Activity)
  useEffect(() => {
    if (!focusedNodeId) return;
    setInspectedNodeId(focusedNodeId);
    // Ensure direction matches if node belongs to another direction
    if (graph && !graph.nodes.some((n) => n.node_id === focusedNodeId)) {
      void client
        .getNode(focusedNodeId)
        .then((n) => {
          if (n.direction_id && n.direction_id !== selectedDirectionId) {
            selectDirection(n.direction_id, false);
          }
        })
        .catch(() => {
          // Drawer will display any error if node is missing
        });
    }
  }, [client, focusedNodeId, graph, selectDirection, selectedDirectionId]);

  const resetGraphFilters = useCallback(() => {
    setSelectedStages(new Set());
    setLineageFilter('ALL');
    setTaintFilter('ALL');
    setDisputeFilter('ALL');
    setActiveLeaseOnly(false);
    setMetricFilterValue('');
    setSearchQuery('');
  }, []);

  // Reset replay mode & conditional graph filters when switching directions
  useEffect(() => {
    setSelectedGraphNodeId(null);
    setIsReplaying(false);
    setReplayIndex(0);
    setNodeEventsById(new Map());
    setTimelineTicks([]);
    resetGraphFilters();
  }, [directionId, resetGraphFilters]);

  const loadGraphAndTimeline = useCallback(
    async (targetDirectionId: string, silent = false) => {
      if (!silent) {
        setGraphLoading(true);
        setGraphError(null);
      }
      try {
        const [rawGraph, nodePage] = await Promise.all([
          client.getDirectionGraph(targetDirectionId, {
            include_informational: true,
          }),
          client
            .listDirectionNodes(targetDirectionId, { limit: 200 })
            .catch(() => null),
        ]);

        // Enrich graph nodes with active_lease_count & max_concurrent_leases from /nodes
        const leaseByNode = new Map<string, { active: number; max: number }>();
        if (nodePage) {
          for (const item of nodePage.items) {
            leaseByNode.set(item.node_id, {
              active: item.active_lease_count,
              max: item.max_concurrent_leases,
            });
          }
        }

        const enrichedGraph: DirectionGraphResponse = {
          ...rawGraph,
          nodes: rawGraph.nodes.map((n) => {
            const leaseInfo = leaseByNode.get(n.node_id);
            return leaseInfo
              ? {
                  ...n,
                  active_lease_count: leaseInfo.active,
                  max_concurrent_leases: leaseInfo.max,
                }
              : n;
          }),
        };
        setGraph(enrichedGraph);

        // Fetch chronological node events for Time-Scrubber replay & re-pin detection
        if (enrichedGraph.nodes.length === 0) {
          setNodeEventsById(new Map());
          setTimelineTicks([]);
          return;
        }

        setTimelineLoading(true);
        try {
          const eventMap = new Map<string, NodeEvent[]>();
          const ticks: TimelineTick[] = [];
          const batchSize = 12;
          for (let i = 0; i < enrichedGraph.nodes.length; i += batchSize) {
            const slice = enrichedGraph.nodes.slice(i, i + batchSize);
            const results = await Promise.all(
              slice.map((n) =>
                client.getNodeEvents(n.node_id).catch(() => null),
              ),
            );
            for (const res of results) {
              if (!res) continue;
              eventMap.set(res.node_id, res.events);
              for (const ev of res.events) {
                ticks.push({
                  timestamp: ev.timestamp,
                  nodeId: res.node_id,
                  kind: ev.kind,
                  txId: ev.tx_id,
                  actorId: ev.actor_id ?? 'Hidden',
                  label: eventLabel(ev),
                });
              }
            }
          }

          ticks.sort(
            (a, b) =>
              a.timestamp - b.timestamp ||
              a.nodeId.localeCompare(b.nodeId) ||
              a.txId.localeCompare(b.txId),
          );
          setNodeEventsById(eventMap);
          setTimelineTicks(ticks);
          setReplayIndex((prev) =>
            ticks.length === 0 ? 0 : Math.min(prev, ticks.length - 1),
          );
        } finally {
          setTimelineLoading(false);
        }
      } catch (err) {
        if (err instanceof ApiError) {
          setGraphError(`${err.code}: ${err.message}`);
        } else if (err instanceof Error) {
          setGraphError(err.message);
        } else {
          setGraphError('Failed to load direction graph');
        }
      } finally {
        if (!silent) setGraphLoading(false);
      }
    },
    [client],
  );

  const loadFrontier = useCallback(
    async (targetDirectionId: string, silent = false) => {
      if (!silent) setFrontierLoading(true);
      try {
        const res = await client.getDirectionFrontier(targetDirectionId, {
          sort_by: sortBy ?? undefined,
          order: sortBy ? sortOrder : undefined,
          exclude_tainted: excludeTainted,
          exclude_disputed: excludeDisputed,
          limit: 50,
        });
        setFrontierNodes(res.items);
      } catch {
        setFrontierNodes([]);
      } finally {
        if (!silent) setFrontierLoading(false);
      }
    },
    [client, excludeDisputed, excludeTainted, sortBy, sortOrder],
  );

  useEffect(() => {
    if (!directionId) {
      setGraph(null);
      setFrontierNodes([]);
      return;
    }
    void loadGraphAndTimeline(directionId);
  }, [directionId, clockVersion, loadGraphAndTimeline]);

  useEffect(() => {
    if (!directionId) return;
    void loadFrontier(directionId);
  }, [directionId, clockVersion, loadFrontier]);

  // Live SSE refresh subscription
  const sseDebounceRef = useRef<number | null>(null);
  useEffect(() => {
    if (!directionId) return;
    const unsub = subscribeSse((evt) => {
      if (evt.type !== 'domain') return;
      if (evt.data.direction_id && evt.data.direction_id !== directionId) {
        return;
      }
      if (sseDebounceRef.current !== null) {
        window.clearTimeout(sseDebounceRef.current);
      }
      sseDebounceRef.current = window.setTimeout(() => {
        void loadGraphAndTimeline(directionId, true);
        void loadFrontier(directionId, true);
      }, 280);
    });
    return () => {
      unsub();
      if (sseDebounceRef.current !== null) {
        window.clearTimeout(sseDebounceRef.current);
      }
    };
  }, [directionId, loadFrontier, loadGraphAndTimeline, subscribeSse]);

  const displayedGraph = useMemo(() => {
    if (!graph) return null;
    if (!isReplaying || timelineTicks.length === 0) return graph;
    const clampedIdx = Math.max(0, Math.min(timelineTicks.length - 1, replayIndex));
    const tick = timelineTicks[clampedIdx];
    if (!tick) return graph;
    return replayGraphAtTime(graph, nodeEventsById, tick.timestamp, direction);
  }, [direction, graph, isReplaying, nodeEventsById, replayIndex, timelineTicks]);

  // Compute re-pinned parent->child structural edge pairs from node event logs
  const repinPairs = useMemo(() => {
    const pairs = new Set<string>();
    const replayTs =
      isReplaying && timelineTicks.length > 0
        ? (timelineTicks[Math.max(0, Math.min(timelineTicks.length - 1, replayIndex))]
            ?.timestamp ?? null)
        : null;
    for (const [childNodeId, events] of nodeEventsById.entries()) {
      for (const ev of events) {
        if (ev.kind === 'PARENT_REPINNED') {
          if (replayTs === null || ev.timestamp <= replayTs) {
            pairs.add(`${ev.parent_node_id}->${childNodeId}`);
          }
        }
      }
    }
    return pairs;
  }, [isReplaying, nodeEventsById, replayIndex, timelineTicks]);

  // Evaluate conditional node display filters
  const parsedMetricThreshold = useMemo(() => {
    const trimmed = metricFilterValue.trim();
    if (trimmed === '') return null;
    const num = Number(trimmed);
    return Number.isFinite(num) ? num : null;
  }, [metricFilterValue]);

  const effectiveMetricKey =
    metricFilterKey && metricKeys.includes(metricFilterKey)
      ? metricFilterKey
      : (metricKeys[0] ?? '');

  const hasActiveFilters =
    selectedStages.size > 0 ||
    lineageFilter !== 'ALL' ||
    taintFilter !== 'ALL' ||
    disputeFilter !== 'ALL' ||
    activeLeaseOnly ||
    (parsedMetricThreshold !== null && effectiveMetricKey.length > 0) ||
    searchQuery.trim().length > 0;

  const matchedNodeIds = useMemo(() => {
    const matched = new Set<string>();
    if (!displayedGraph) return matched;
    const query = searchQuery.trim().toLowerCase();

    for (const node of displayedGraph.nodes) {
      if (selectedStages.size > 0 && !selectedStages.has(node.effective_stage)) {
        continue;
      }
      if (lineageFilter !== 'ALL' && node.lineage_kind !== lineageFilter) {
        continue;
      }
      if (taintFilter === 'UNTAINTED' && node.tainted) {
        continue;
      }
      if (taintFilter === 'TAINTED' && !node.tainted) {
        continue;
      }
      if (disputeFilter === 'CONTESTED' && node.disputes.open_count === 0) {
        continue;
      }
      if (disputeFilter === 'UNDISPUTED' && node.disputes.open_count > 0) {
        continue;
      }
      if (activeLeaseOnly && (node.active_lease_count ?? 0) <= 0) {
        continue;
      }
      if (parsedMetricThreshold !== null && effectiveMetricKey) {
        const val = node.metrics[effectiveMetricKey];
        if (typeof val !== 'number' || !Number.isFinite(val)) {
          continue;
        }
        if (metricFilterOp === 'gte' && val < parsedMetricThreshold) {
          continue;
        }
        if (metricFilterOp === 'lte' && val > parsedMetricThreshold) {
          continue;
        }
      }
      if (query.length > 0) {
        const matchesId = node.node_id.toLowerCase().includes(query);
        const matchesTx = node.head_tx_id.toLowerCase().includes(query);
        if (!matchesId && !matchesTx) {
          continue;
        }
      }
      matched.add(node.node_id);
    }
    return matched;
  }, [
    activeLeaseOnly,
    displayedGraph,
    disputeFilter,
    effectiveMetricKey,
    lineageFilter,
    metricFilterOp,
    parsedMetricThreshold,
    searchQuery,
    selectedStages,
    taintFilter,
  ]);

  const toggleStageFilter = (stage: NodeStage) => {
    setSelectedStages((prev) => {
      const next = new Set(prev);
      if (next.has(stage)) {
        next.delete(stage);
      } else {
        next.add(stage);
      }
      return next;
    });
  };

  const stats = useMemo(() => {
    const g = displayedGraph;
    if (!g) {
      return { total: 0, accepted: 0, tainted: 0, contested: 0, activeLeases: 0 };
    }
    let accepted = 0;
    let tainted = 0;
    let contested = 0;
    let activeLeases = 0;
    for (const n of g.nodes) {
      if (n.effective_stage === 'ACCEPTED' && !n.tainted) accepted += 1;
      if (n.tainted) tainted += 1;
      if (n.disputes.open_count > 0) contested += 1;
      activeLeases += n.active_lease_count ?? 0;
    }
    return {
      total: g.nodes.length,
      accepted,
      tainted,
      contested,
      activeLeases,
    };
  }, [displayedGraph]);

  const handleCloseDrawer = useCallback(() => {
    setInspectedNodeId(null);
    clearFocusedNode();
  }, [clearFocusedNode]);

  if (!direction) {
    return (
      <div className="panel">
        <div className="empty-state">
          <h2 className="empty-state-title">No research direction selected</h2>
          <p className="empty-state-body">
            Create or approve a research direction before inspecting its hypothesis
            graph and frontier.
          </p>
          <button
            type="button"
            className="btn btn-primary"
            style={{ marginTop: 8 }}
            onClick={() => setActiveView('directions')}
          >
            Go to directions
          </button>
        </div>
      </div>
    );
  }

  const totalGraphNodes = displayedGraph?.nodes.length ?? 0;
  const shownGraphNodes = hasActiveFilters ? matchedNodeIds.size : totalGraphNodes;

  const filterBar = (
    <div className="graph-filter-bar" role="region" aria-label="Conditional node filters">
      <div className="graph-filter-row">
        <div className="graph-filter-group">
          <span className="graph-filter-label">Stage</span>
          {FILTER_STAGES.map(({ stage, label, dotColor }) => {
            const active = selectedStages.has(stage);
            return (
              <button
                key={stage}
                type="button"
                className={`filter-stage-chip ${active ? 'active' : ''}`}
                aria-pressed={active}
                onClick={() => toggleStageFilter(stage)}
              >
                <span className="stage-dot" style={{ background: dotColor }} />
                <span>{label}</span>
              </button>
            );
          })}

          <span className="graph-filter-divider" aria-hidden="true" />

          <div className="filter-search-wrap">
            <Search size={12} strokeWidth={1.75} className="filter-search-icon" />
            <input
              type="search"
              className="filter-search-input"
              placeholder="Filter node or tx ID"
              aria-label="Search by node ID or head transaction ID"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
        </div>

        <div className="graph-filter-group">
          <span className="filter-readout tabular">
            Showing <strong>{shownGraphNodes}</strong> / {totalGraphNodes} nodes
          </span>

          <div
            className="filter-segmented"
            role="group"
            aria-label="Filtered node display mode"
          >
            <button
              type="button"
              className={`filter-segmented-btn ${
                filterDisplayMode === 'hide' ? 'active' : ''
              }`}
              aria-pressed={filterDisplayMode === 'hide'}
              onClick={() => setFilterDisplayMode('hide')}
            >
              Hide
            </button>
            <button
              type="button"
              className={`filter-segmented-btn ${
                filterDisplayMode === 'dim' ? 'active' : ''
              }`}
              aria-pressed={filterDisplayMode === 'dim'}
              onClick={() => setFilterDisplayMode('dim')}
            >
              Dim
            </button>
          </div>

          <button
            type="button"
            className="btn btn-xs"
            disabled={!hasActiveFilters}
            onClick={resetGraphFilters}
          >
            <RotateCcw size={12} strokeWidth={1.5} />
            <span>Reset</span>
          </button>
        </div>
      </div>

      <div className="graph-filter-row">
        <div className="graph-filter-group">
          <span className="graph-filter-label">Lineage</span>
          <div className="filter-segmented" role="group" aria-label="Filter by lineage kind">
            {(['ALL', 'NOVEL', 'EXPLOIT', 'COMBINED'] as LineageFilter[]).map((kind) => (
              <button
                key={kind}
                type="button"
                className={`filter-segmented-btn ${
                  lineageFilter === kind ? 'active' : ''
                }`}
                aria-pressed={lineageFilter === kind}
                onClick={() => setLineageFilter(kind)}
              >
                {kind === 'ALL' ? 'All' : kind}
              </button>
            ))}
          </div>

          <span className="graph-filter-divider" aria-hidden="true" />

          <label className="graph-filter-group" style={{ gap: 4 }}>
            <span className="graph-filter-label">Taint</span>
            <select
              className="filter-compact-select"
              aria-label="Filter by taint status"
              value={taintFilter}
              onChange={(e) => setTaintFilter(e.target.value as TaintFilter)}
            >
              <option value="ALL">All</option>
              <option value="UNTAINTED">Untainted</option>
              <option value="TAINTED">Tainted</option>
            </select>
          </label>

          <label className="graph-filter-group" style={{ gap: 4 }}>
            <span className="graph-filter-label">Disputes</span>
            <select
              className="filter-compact-select"
              aria-label="Filter by dispute status"
              value={disputeFilter}
              onChange={(e) => setDisputeFilter(e.target.value as DisputeFilter)}
            >
              <option value="ALL">All</option>
              <option value="CONTESTED">Contested</option>
              <option value="UNDISPUTED">Undisputed</option>
            </select>
          </label>

          <button
            type="button"
            className={`filter-stage-chip ${activeLeaseOnly ? 'active' : ''}`}
            aria-pressed={activeLeaseOnly}
            onClick={() => setActiveLeaseOnly((v) => !v)}
          >
            <span>Has active lease</span>
          </button>

          {metricKeys.length > 0 ? (
            <>
              <span className="graph-filter-divider" aria-hidden="true" />
              <div className="graph-filter-group" style={{ gap: 4 }}>
                <span className="graph-filter-label">Metric</span>
                <select
                  className="filter-compact-select mono"
                  aria-label="Metric for threshold filter"
                  value={effectiveMetricKey}
                  onChange={(e) => setMetricFilterKey(e.target.value)}
                >
                  {metricKeys.map((key) => (
                    <option key={key} value={key}>
                      {key}
                    </option>
                  ))}
                </select>
                <select
                  className="filter-compact-select mono"
                  aria-label="Metric comparison operator"
                  value={metricFilterOp}
                  onChange={(e) => setMetricFilterOp(e.target.value as MetricFilterOp)}
                >
                  <option value="gte">≥</option>
                  <option value="lte">≤</option>
                </select>
                <input
                  type="number"
                  step="any"
                  className="filter-metric-input"
                  placeholder="0.70"
                  aria-label="Metric threshold value"
                  value={metricFilterValue}
                  onChange={(e) => setMetricFilterValue(e.target.value)}
                />
              </div>
            </>
          ) : null}
        </div>
      </div>
    </div>
  );

  return (
    <div className="observatory-grid">
      <div className="view-header">
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <h1 className="view-title">Swarm graph and frontier</h1>
            <DirectionStatusBadge status={direction.status} />
          </div>
          <p className="view-description">
            Observe structural lineage, quarantine waves, active worker leases, and
            eligible frontier performance for {direction.title}.
          </p>
        </div>

        <div className="view-actions">
          <select
            className="select select-sm mono"
            style={{ width: 'auto', minWidth: 220 }}
            aria-label="Select research direction"
            value={direction.direction_id}
            onChange={(e) => selectDirection(e.target.value, false)}
          >
            {directions.map((d) => (
              <option key={d.direction_id} value={d.direction_id}>
                {d.direction_id} ({d.status})
              </option>
            ))}
          </select>

          <button
            type="button"
            className="btn btn-sm"
            disabled={graphLoading}
            onClick={() => {
              if (directionId) {
                void loadGraphAndTimeline(directionId);
                void loadFrontier(directionId);
              }
            }}
          >
            <RefreshCw size={14} strokeWidth={1.5} />
            <span>{graphLoading ? 'Refreshing' : 'Refresh'}</span>
          </button>
        </div>
      </div>

      {/* Quiet Telemetry Summary */}
      <div className="stat-row">
        <div className="stat-tile">
          <span className="stat-label">Graph nodes</span>
          <span className="stat-value">{stats.total}</span>
          <span className="stat-meta">
            {displayedGraph?.structural_edges.length ?? 0} structural edges
          </span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Eligible frontier</span>
          <span className="stat-value">{stats.accepted}</span>
          <span className="stat-meta">Accepted and untainted</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Active leases</span>
          <span className="stat-value">{stats.activeLeases}</span>
          <span className="stat-meta">
            Cap {direction.max_concurrent_leases} per node
          </span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Quarantined / contested</span>
          <span
            className="stat-value"
            style={
              stats.tainted > 0 || stats.contested > 0
                ? { color: 'var(--taint-fg)' }
                : undefined
            }
          >
            {stats.tainted} / {stats.contested}
          </span>
          <span className="stat-meta">Tainted nodes / open disputes</span>
        </div>
      </div>

      {graphError ? (
        <div className="banner banner-error" role="alert">
          <AlertCircle size={16} strokeWidth={1.5} />
          <span>{graphError}</span>
        </div>
      ) : null}

      {/* Centerpiece Interactive DAG + Conditional Filter Bar + Time-Scrubber */}
      <div className="panel dag-panel">
        {displayedGraph ? (
          <DagCanvas
            graph={displayedGraph}
            selectedNodeId={inspectedNodeId ?? selectedGraphNodeId}
            primaryMetricName={sortBy ?? metricKeys[0] ?? null}
            defaultMaxLeases={direction.max_concurrent_leases}
            replayMode={isReplaying}
            repinPairs={repinPairs}
            matchedNodeIds={matchedNodeIds}
            filterActive={hasActiveFilters}
            filterDisplayMode={filterDisplayMode}
            filterBar={filterBar}
            onSelectNode={setSelectedGraphNodeId}
            onInspectNode={setInspectedNodeId}
          />
        ) : (
          <div className="empty-state" style={{ minHeight: 340, justifyContent: 'center' }}>
            <p className="empty-state-body">
              {graphLoading ? 'Loading direction graph' : 'No graph data available'}
            </p>
          </div>
        )}

        <TimeScrubber
          ticks={timelineTicks}
          loading={timelineLoading}
          isReplaying={isReplaying}
          currentIndex={replayIndex}
          onChangeIndex={(idx) => setReplayIndex(idx)}
          onEnterReplay={() => setIsReplaying(true)}
          onExitReplay={() => setIsReplaying(false)}
        />
      </div>

      {/* Frontier Table & Metric Trend Chart */}
      <MetricChart
        direction={direction}
        graph={displayedGraph}
        frontierNodes={frontierNodes}
        frontierLoading={frontierLoading}
        sortBy={sortBy}
        sortOrder={sortOrder}
        excludeTainted={excludeTainted}
        excludeDisputed={excludeDisputed}
        onChangeSortBy={(m) => {
          setSortBy(m);
          const spec = direction.indexed_metrics[m];
          if (spec) setSortOrder(spec.order);
        }}
        onToggleOrder={() =>
          setSortOrder((prev) => (prev === 'desc' ? 'asc' : 'desc'))
        }
        onToggleExcludeTainted={setExcludeTainted}
        onToggleExcludeDisputed={setExcludeDisputed}
        onSelectNode={(id) => setInspectedNodeId(id)}
      />

      {/* Slide-over Node Inspector Drawer */}
      <NodeInspectorDrawer
        nodeId={inspectedNodeId}
        direction={direction}
        onClose={handleCloseDrawer}
        onNavigateNode={(id) => setInspectedNodeId(id)}
        onDisputeOpened={() => {
          if (directionId) {
            void loadGraphAndTimeline(directionId, true);
            void loadFrontier(directionId, true);
          }
        }}
      />
    </div>
  );
}
