import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, RefreshCw } from 'lucide-react';
import { ApiError } from '../api/client';
import type {
  DirectionGraphResponse,
  MetricOrder,
  NodeEvent,
  NodeSummary,
} from '../api/types';
import { DirectionStatusBadge } from '../components/StageBadge';
import { DagCanvas } from '../components/graph/DagCanvas';
import { MetricChart } from '../components/graph/MetricChart';
import { NodeInspectorDrawer } from '../components/graph/NodeInspectorDrawer';
import { TimeScrubber, type TimelineTick } from '../components/graph/TimeScrubber';
import { replayGraphAtTime } from '../components/graph/dagLayout';
import '../components/graph/graph.css';
import { useConnection } from '../state/connection';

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
    isAuthenticated,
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

  // Keep sortBy & default order aligned when switching directions
  useEffect(() => {
    if (!direction) {
      setSortBy(null);
      return;
    }
    const keys = Object.keys(direction.indexed_metrics);
    const first = keys[0];
    if (!first) {
      setSortBy(null);
      return;
    }
    setSortBy((prev) => {
      if (prev && keys.includes(prev)) return prev;
      const spec = direction.indexed_metrics[first];
      if (spec) setSortOrder(spec.order);
      return first;
    });
  }, [direction]);

  // Respond to external focusNodeId navigation (from ExternalRefs/Disputes/Leases/Activity)
  useEffect(() => {
    if (!focusedNodeId) return;
    setInspectedNodeId(focusedNodeId);
    // Ensure direction matches if node belongs to another direction
    if (
      graph &&
      !graph.nodes.some((n) => n.node_id === focusedNodeId)
    ) {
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

  // Reset replay mode when switching directions
  useEffect(() => {
    setSelectedGraphNodeId(null);
    setIsReplaying(false);
    setReplayIndex(0);
    setNodeEventsById(new Map());
    setTimelineTicks([]);
  }, [directionId]);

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

        // Fetch chronological node events for Time-Scrubber replay
        if (enrichedGraph.nodes.length === 0) {
          setNodeEventsById(new Map());
          setTimelineTicks([]);
          return;
        }

        setTimelineLoading(true);
        try {
          // Query unified activity stream when authenticated (ordered asc)
          // and fetch exact per-node event logs for deterministic projection replay.
          if (isAuthenticated) {
            void client
              .listActivity({
                direction_id: targetDirectionId,
                kinds: ['node_event'],
                order: 'asc',
                limit: 200,
              })
              .catch(() => null);
          }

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
    [client, isAuthenticated],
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

      {/* Centerpiece Interactive DAG + Time-Scrubber */}
      <div className="panel dag-panel">
        {displayedGraph ? (
          <DagCanvas
            graph={displayedGraph}
            selectedNodeId={inspectedNodeId ?? selectedGraphNodeId}
            primaryMetricName={sortBy ?? metricKeys[0] ?? null}
            defaultMaxLeases={direction.max_concurrent_leases}
            replayMode={isReplaying}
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
