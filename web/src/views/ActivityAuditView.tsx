import { Fragment, useCallback, useEffect, useMemo, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Pause,
  Play,
  RefreshCw,
} from 'lucide-react';
import { useConnection } from '../state/connection';
import { AuthRequiredState } from '../components/ops/AuthRequiredState';
import {
  extractErrorMessage,
  formatActivityKind,
  formatRelativeTime,
  formatTimestamp,
  shortId,
  useLiveNow,
} from '../components/ops/format';
import type {
  ActivityItem,
  ActivityKind,
  ActorSummary,
  FrictionSsePayload,
  JsonObject,
} from '../api/types';
import '../components/ops/ops.css';

const ALL_ACTIVITY_KINDS: readonly ActivityKind[] = [
  'node_event',
  'attestation',
  'dispute',
  'lease',
  'direction_event',
  'friction',
];

const KIND_BADGE_TONE: Record<ActivityKind, string> = {
  node_event: 'badge-accent',
  attestation: 'badge-stage-EVIDENCED',
  dispute: 'badge-tainted',
  lease: 'badge-ok',
  direction_event: 'badge-stage-VERIFIED',
  friction: 'badge-danger',
};

interface ConfigDiffRow {
  field: string;
  before: string;
  after: string;
}

function formatDiffVal(value: unknown): string {
  if (value === undefined) return '—';
  if (value === null) return 'null';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

/**
 * Extracts before/after configuration diff entries from direction_event details.
 * Supports { diff: { field: { before, after } } }, { before: {...}, after: {...} },
 * and nested { data: { ... } } envelopes.
 */
function extractConfigDiffs(details: JsonObject): ConfigDiffRow[] {
  const root = isPlainObject(details.data) ? details.data : (details as Record<string, unknown>);
  const rows: ConfigDiffRow[] = [];

  if (isPlainObject(root.diff)) {
    for (const [field, change] of Object.entries(root.diff)) {
      if (isPlainObject(change)) {
        const beforeVal = 'before' in change ? change.before : change.old;
        const afterVal = 'after' in change ? change.after : change.new;
        rows.push({
          field,
          before: formatDiffVal(beforeVal),
          after: formatDiffVal(afterVal),
        });
      }
    }
    if (rows.length > 0) return rows;
  }

  const beforeObj = isPlainObject(root.before) ? root.before : null;
  const afterObj = isPlainObject(root.after) ? root.after : null;
  if (beforeObj || afterObj) {
    const keys = new Set<string>([
      ...Object.keys(beforeObj ?? {}),
      ...Object.keys(afterObj ?? {}),
    ]);
    const changedFields = Array.isArray(root.changed_fields)
      ? root.changed_fields.filter((k): k is string => typeof k === 'string')
      : Array.from(keys);

    for (const field of changedFields) {
      const b = beforeObj?.[field];
      const a = afterObj?.[field];
      if (JSON.stringify(b) !== JSON.stringify(a) || changedFields.length > 0) {
        rows.push({
          field,
          before: formatDiffVal(b),
          after: formatDiffVal(a),
        });
      }
    }
  }

  return rows;
}

function readDetailString(details: Record<string, unknown>, keys: string[]): string | null {
  for (const key of keys) {
    const val = details[key];
    if (typeof val === 'string' && val.length > 0) return val;
  }
  if (isPlainObject(details.data)) {
    for (const key of keys) {
      const val = details.data[key];
      if (typeof val === 'string' && val.length > 0) return val;
    }
  }
  return null;
}

function readDetailStringArray(details: Record<string, unknown>, key: string): string[] {
  const val = details[key];
  if (Array.isArray(val)) {
    return val.filter((v): v is string => typeof v === 'string' && v.length > 0);
  }
  return [];
}

function dismissalKindBadgeClass(kind: string): string {
  if (kind === 'FRIVOLOUS') return 'badge badge-danger mono';
  if (kind === 'GOOD_FAITH') return 'badge badge-ok mono';
  return 'badge mono';
}

function frictionSseToActivity(evt: FrictionSsePayload): ActivityItem {
  const details: JsonObject = {
    kind: evt.kind,
    method: evt.method,
    path: evt.path,
    status_code: evt.status_code,
    error_code: evt.error_code,
    message: evt.message,
  };
  if (evt.retry_after_sec !== undefined) {
    details.retry_after_sec = evt.retry_after_sec;
  }

  const summary =
    evt.kind === 'lease_released'
      ? `Lease released: ${evt.message}`
      : `${evt.status_code} ${evt.error_code ?? 'ERROR'} ${evt.method} ${evt.path}: ${evt.message}`;

  return {
    id: evt.id,
    timestamp: evt.timestamp,
    kind: 'friction',
    actor_id: evt.actor_id || null,
    direction_id: evt.direction_id ?? null,
    node_id: evt.node_id ?? null,
    lease_id: evt.lease_id ?? null,
    dispute_id: null,
    summary,
    details,
  };
}

function formatActorOption(actor: ActorSummary): string {
  const parts: string[] = [];
  if (actor.event_count > 0) parts.push(`${actor.event_count} events`);
  if (actor.lease_count > 0) parts.push(`${actor.lease_count} leases`);
  if (actor.attestation_count > 0) parts.push(`${actor.attestation_count} attest`);
  if (actor.dispute_count > 0) parts.push(`${actor.dispute_count} disputes`);
  if (actor.friction_count > 0) parts.push(`${actor.friction_count} friction`);
  return parts.length > 0 ? `${actor.actor_id} (${parts.join(', ')})` : actor.actor_id;
}

export function ActivityAuditView() {
  const {
    client,
    health,
    isAuthenticated,
    directions,
    sseStatus,
    subscribeSse,
    clockVersion,
    testClockNow,
    effectiveNow,
    openNodeInspector,
    selectDirection,
  } = useConnection();

  const now = useLiveNow(
    effectiveNow,
    testClockNow,
    health?.test_clock_enabled === true,
  );

  // Filter state
  const [directionFilter, setDirectionFilter] = useState<string>('');
  const [actorFilter, setActorFilter] = useState<string>('');
  const [selectedKinds, setSelectedKinds] = useState<ActivityKind[]>([]);
  const [order, setOrder] = useState<'desc' | 'asc'>('desc');
  const [liveEnabled, setLiveEnabled] = useState<boolean>(true);

  // Actors metadata
  const [actors, setActors] = useState<ActorSummary[]>([]);

  // Activity feed state
  const [items, setItems] = useState<ActivityItem[]>([]);
  const [liveIds, setLiveIds] = useState<Record<string, boolean>>({});
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  // Expanded row map
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});

  const loadActors = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const res = await client.listActors({
        direction_id: directionFilter || undefined,
      });
      setActors(res.items);
    } catch {
      // Non-fatal
    }
  }, [client, directionFilter, isAuthenticated]);

  const loadActivity = useCallback(
    async (cursor?: string, append = false) => {
      if (!isAuthenticated) return;
      if (append) {
        setLoadingMore(true);
      } else {
        setLoading(true);
        setError(null);
      }
      try {
        const res = await client.listActivity({
          direction_id: directionFilter || undefined,
          actor_id: actorFilter || undefined,
          kinds: selectedKinds.length > 0 ? selectedKinds : undefined,
          order,
          cursor,
          limit: 50,
        });
        setItems((prev) => (append ? [...prev, ...res.items] : res.items));
        setNextCursor(res.next_cursor);
      } catch (err) {
        setError(extractErrorMessage(err));
      } finally {
        setLoading(false);
        setLoadingMore(false);
      }
    },
    [actorFilter, client, directionFilter, isAuthenticated, order, selectedKinds],
  );

  // Prepend newly committed persisted items without disturbing existing scroll/expansion
  const mergeLatestTop = useCallback(async () => {
    if (!isAuthenticated || order !== 'desc') return;
    try {
      const res = await client.listActivity({
        direction_id: directionFilter || undefined,
        actor_id: actorFilter || undefined,
        kinds: selectedKinds.length > 0 ? selectedKinds : undefined,
        order: 'desc',
        limit: 25,
      });
      setItems((prev) => {
        const existingIds = new Set(prev.map((i) => i.id));
        const incoming = res.items.filter((i) => !existingIds.has(i.id));
        if (incoming.length === 0) return prev;
        setLiveIds((curr) => {
          const next = { ...curr };
          for (const item of incoming) next[item.id] = true;
          return next;
        });
        return [...incoming, ...prev];
      });
    } catch {
      // Ignore transient live merge failure
    }
  }, [actorFilter, client, directionFilter, isAuthenticated, order, selectedKinds]);

  useEffect(() => {
    void loadActors();
  }, [loadActors, clockVersion]);

  useEffect(() => {
    void loadActivity();
  }, [loadActivity, clockVersion]);

  // Live SSE prepend subscription
  useEffect(() => {
    if (!isAuthenticated || !liveEnabled) return;
    let domainTimer: number | null = null;

    const unsubscribe = subscribeSse((evt) => {
      if (evt.type === 'friction') {
        const matchesKind =
          selectedKinds.length === 0 || selectedKinds.includes('friction');
        const matchesDir = !directionFilter || evt.data.direction_id === directionFilter;
        const matchesActor = !actorFilter || evt.data.actor_id === actorFilter;
        if (matchesKind && matchesDir && matchesActor && order === 'desc') {
          const nextItem = frictionSseToActivity(evt.data);
          setItems((prev) => {
            if (prev.some((i) => i.id === nextItem.id)) return prev;
            return [nextItem, ...prev];
          });
          setLiveIds((curr) => ({ ...curr, [nextItem.id]: true }));
        }
        void loadActors();
      } else if (evt.type === 'domain') {
        if (domainTimer !== null) window.clearTimeout(domainTimer);
        domainTimer = window.setTimeout(() => {
          domainTimer = null;
          if (order === 'desc') {
            void mergeLatestTop();
          } else {
            void loadActivity();
          }
          void loadActors();
        }, 220);
      }
    });

    return () => {
      unsubscribe();
      if (domainTimer !== null) window.clearTimeout(domainTimer);
    };
  }, [
    actorFilter,
    directionFilter,
    isAuthenticated,
    liveEnabled,
    loadActivity,
    loadActors,
    mergeLatestTop,
    order,
    selectedKinds,
    subscribeSse,
  ]);

  const toggleKind = (kind: ActivityKind) => {
    setSelectedKinds((prev) =>
      prev.includes(kind) ? prev.filter((k) => k !== kind) : [...prev, kind],
    );
  };

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const selectedActorSummary = useMemo(
    () => actors.find((a) => a.actor_id === actorFilter) ?? null,
    [actorFilter, actors],
  );

  if (!isAuthenticated) {
    return (
      <>
        <div className="view-header">
          <div>
            <h1 className="view-title">Activity and audit feed</h1>
            <p className="view-description">
              Chronological ledger of node events, attestations, disputes, leases,
              direction configuration changes, and swarm friction
            </p>
          </div>
        </div>
        <AuthRequiredState
          title="Authentication required for activity audit feed"
          description="Sign in with any valid AVGRS bearer token to inspect the unified chronological audit trail and per-actor activity counts."
        />
      </>
    );
  }

  return (
    <>
      <div className="view-header">
        <div>
          <h1 className="view-title">Activity and audit feed</h1>
          <p className="view-description">
            Unified chronological audit log across node events, attestations, disputes,
            leases, Direction config diffs, and swarm friction
          </p>
        </div>
        <div className="view-actions">
          <button
            type="button"
            className={`btn btn-sm ${liveEnabled ? 'btn-primary' : ''}`}
            onClick={() => setLiveEnabled((prev) => !prev)}
            title={
              liveEnabled
                ? 'Pause live SSE prepending'
                : 'Resume live SSE prepending'
            }
          >
            {liveEnabled ? (
              <Pause size={16} strokeWidth={1.5} aria-hidden="true" />
            ) : (
              <Play size={16} strokeWidth={1.5} aria-hidden="true" />
            )}
            {liveEnabled ? 'Live stream on' : 'Live stream paused'}
          </button>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              void loadActivity();
              void loadActors();
            }}
            disabled={loading}
          >
            <RefreshCw size={16} strokeWidth={1.5} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

      {/* Selected Actor Breakdown Strip */}
      {selectedActorSummary ? (
        <div className="stat-row" aria-label="Selected actor breakdown">
          <div className="stat-tile">
            <span className="stat-label">Actor</span>
            <span className="stat-value" style={{ fontSize: 16 }}>
              {selectedActorSummary.actor_id}
            </span>
            <span className="stat-meta">
              Last seen {formatRelativeTime(selectedActorSummary.last_seen_at, now)}
            </span>
          </div>
          <div className="stat-tile">
            <span className="stat-label">Node events</span>
            <span className="stat-value">{selectedActorSummary.event_count}</span>
            <span className="stat-meta">
              {selectedActorSummary.attestation_count} attestations
            </span>
          </div>
          <div className="stat-tile">
            <span className="stat-label">Leases</span>
            <span className="stat-value">{selectedActorSummary.lease_count}</span>
            <span className="stat-meta">
              {selectedActorSummary.dispute_count} disputes
            </span>
          </div>
          <div className="stat-tile">
            <span className="stat-label">Friction events</span>
            <span className="stat-value">{selectedActorSummary.friction_count}</span>
            <span className="stat-meta">4xx errors and releases</span>
          </div>
        </div>
      ) : null}

      <section className="panel" aria-label="Chronological audit feed">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Audit stream</h2>
            <p className="panel-subtitle">
              Click any entry to inspect transaction IDs, receipt hashes, and Direction
              config diffs
            </p>
          </div>
          <div className="ops-row-inline">
            <span className="sse-pill">
              <span
                className={`status-dot ${
                  !liveEnabled
                    ? 'warn'
                    : sseStatus === 'connected'
                      ? 'ok'
                      : sseStatus === 'reconnecting' || sseStatus === 'connecting'
                        ? 'warn'
                        : 'error'
                }`}
              />
              <span>
                {!liveEnabled
                  ? 'Paused'
                  : sseStatus === 'connected'
                    ? 'Streaming'
                    : sseStatus}
              </span>
            </span>
            <div className="segmented" role="tablist" aria-label="Chronological order">
              <button
                type="button"
                role="tab"
                aria-selected={order === 'desc'}
                className={`segmented-btn ${order === 'desc' ? 'active' : ''}`}
                onClick={() => setOrder('desc')}
              >
                Newest first
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={order === 'asc'}
                className={`segmented-btn ${order === 'asc' ? 'active' : ''}`}
                onClick={() => setOrder('asc')}
              >
                Oldest first
              </button>
            </div>
          </div>
        </div>

        <div className="ops-filter-bar">
          <div className="ops-stack-sm" style={{ width: '100%' }}>
            <div className="ops-filter-group">
              <label className="ops-filter-field ops-filter-field-wide">
                <span className="ops-filter-label">Actor ({actors.length} seen)</span>
                <select
                  className="select select-sm"
                  value={actorFilter}
                  onChange={(e) => setActorFilter(e.target.value)}
                >
                  <option value="">All actors</option>
                  {actors.map((actor) => (
                    <option key={actor.actor_id} value={actor.actor_id}>
                      {formatActorOption(actor)}
                    </option>
                  ))}
                </select>
              </label>

              <label className="ops-filter-field">
                <span className="ops-filter-label">Direction</span>
                <select
                  className="select select-sm"
                  value={directionFilter}
                  onChange={(e) => setDirectionFilter(e.target.value)}
                >
                  <option value="">All directions</option>
                  {directions.map((d) => (
                    <option key={d.direction_id} value={d.direction_id}>
                      {d.direction_id}
                    </option>
                  ))}
                </select>
              </label>

              {(actorFilter || directionFilter || selectedKinds.length > 0) && (
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => {
                    setActorFilter('');
                    setDirectionFilter('');
                    setSelectedKinds([]);
                  }}
                >
                  Clear filters
                </button>
              )}
            </div>

            <div className="ops-kind-bar" role="group" aria-label="Event kind filters">
              <button
                type="button"
                className={`ops-kind-chip ${selectedKinds.length === 0 ? 'active' : ''}`}
                onClick={() => setSelectedKinds([])}
              >
                All kinds
              </button>
              {ALL_ACTIVITY_KINDS.map((kind) => {
                const active = selectedKinds.includes(kind);
                return (
                  <button
                    key={kind}
                    type="button"
                    aria-pressed={active}
                    className={`ops-kind-chip ${active ? 'active' : ''}`}
                    onClick={() => toggleKind(kind)}
                  >
                    {formatActivityKind(kind)}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {error ? (
          <div className="panel-body-compact">
            <div className="banner banner-error" role="alert">
              <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
              <span>{error}</span>
            </div>
          </div>
        ) : null}

        <div className="panel-scroll" tabIndex={0} role="region" aria-label="Audit stream rows">
          <table className="data-table">
            <thead>
              <tr>
                <th style={{ width: 36 }} aria-label="Expand" />
                <th>Timestamp</th>
                <th>Kind</th>
                <th>Actor</th>
                <th>Target</th>
                <th>Summary</th>
              </tr>
            </thead>
            <tbody>
              {loading && items.length === 0 ? (
                <tr>
                  <td colSpan={6}>
                    <div className="empty-state">
                      <p className="empty-state-body">Loading activity audit feed…</p>
                    </div>
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={6}>
                    <div className="empty-state">
                      <Activity
                        size={18}
                        strokeWidth={1.5}
                        className="text-muted"
                        aria-hidden="true"
                      />
                      <p className="empty-state-title">No matching activity</p>
                      <p className="empty-state-body">
                        Adjust the actor, Direction, or event kind filters to inspect
                        historical events, or leave live streaming enabled to capture new
                        activity.
                      </p>
                    </div>
                  </td>
                </tr>
              ) : (
                items.map((item) => {
                  const isExpanded = Boolean(expandedIds[item.id]);
                  const isLive = Boolean(liveIds[item.id]);
                  const detailsObj = (item.details ?? {}) as Record<string, unknown>;
                  const txId = readDetailString(detailsObj, ['tx_id']);
                  const targetTxId = readDetailString(detailsObj, ['target_tx_id']);
                  const resolutionTxIds = readDetailStringArray(
                    detailsObj,
                    'resolution_tx_ids',
                  );
                  const receiptHash = readDetailString(detailsObj, [
                    'gate_receipt_hash',
                    'receipt_hash',
                    'payload_hash',
                  ]);
                  const reasonText = readDetailString(detailsObj, [
                    'reason',
                    'reason_code',
                    'error_code',
                  ]);
                  const dismissalKind = readDetailString(detailsObj, ['dismissal_kind']);
                  const rejectionScope = readDetailString(detailsObj, ['rejection_scope']);
                  const configDiffs =
                    item.kind === 'direction_event'
                      ? extractConfigDiffs(item.details ?? {})
                      : [];

                  return (
                    <Fragment key={item.id}>
                      <tr
                        className={`clickable ${isExpanded ? 'selected' : ''} ${
                          isLive ? 'ops-flash-new' : ''
                        }`}
                        onClick={() => toggleExpand(item.id)}
                      >
                        <td>
                          {isExpanded ? (
                            <ChevronDown
                              size={16}
                              strokeWidth={1.5}
                              className="text-secondary"
                              aria-hidden="true"
                            />
                          ) : (
                            <ChevronRight
                              size={16}
                              strokeWidth={1.5}
                              className="text-muted"
                              aria-hidden="true"
                            />
                          )}
                        </td>
                        <td>
                          <div className="ops-stack-sm" style={{ gap: 2 }}>
                            <span className="mono" style={{ fontSize: 12 }}>
                              {formatTimestamp(item.timestamp)}
                            </span>
                            <span className="mono text-muted" style={{ fontSize: 11 }}>
                              {formatRelativeTime(item.timestamp, now)}
                            </span>
                          </div>
                        </td>
                        <td>
                          <span className={`badge ${KIND_BADGE_TONE[item.kind]}`}>
                            {formatActivityKind(item.kind)}
                          </span>
                        </td>
                        <td>
                          {item.actor_id ? (
                            <button
                              type="button"
                              className="link-btn"
                              style={{ color: 'var(--text-primary)' }}
                              title={`Filter by actor ${item.actor_id}`}
                              onClick={(e) => {
                                e.stopPropagation();
                                setActorFilter(item.actor_id ?? '');
                              }}
                            >
                              {item.actor_id}
                            </button>
                          ) : (
                            <span className="text-muted">—</span>
                          )}
                        </td>
                        <td>
                          <div className="ops-stack-sm" style={{ gap: 2 }}>
                            {item.node_id ? (
                              <button
                                type="button"
                                className="link-btn"
                                title={`Inspect node ${item.node_id}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  openNodeInspector(item.node_id!, item.direction_id);
                                }}
                              >
                                {shortId(item.node_id, 14)}
                              </button>
                            ) : null}
                            {item.direction_id ? (
                              <button
                                type="button"
                                className="link-btn"
                                style={{
                                  color: item.node_id
                                    ? 'var(--text-secondary)'
                                    : 'var(--accent)',
                                  fontSize: item.node_id ? 11.5 : 12.5,
                                }}
                                title={`Open direction ${item.direction_id}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  selectDirection(item.direction_id!, true);
                                }}
                              >
                                {item.direction_id}
                              </button>
                            ) : !item.node_id ? (
                              <span className="text-muted">—</span>
                            ) : null}
                          </div>
                        </td>
                        <td>
                          <div className="ops-row-inline" style={{ gap: 6 }}>
                            <span style={{ fontSize: 13 }}>{item.summary}</span>
                            {dismissalKind ? (
                              <span className={dismissalKindBadgeClass(dismissalKind)}>
                                {dismissalKind}
                              </span>
                            ) : null}
                            {rejectionScope ? (
                              <span className="badge badge-tainted mono">
                                {rejectionScope}
                              </span>
                            ) : null}
                          </div>
                        </td>
                      </tr>

                      {isExpanded ? (
                        <tr className="ops-expand-row">
                          <td colSpan={6}>
                            <div className="ops-expand-content">
                              <div className="kv-grid">
                                <div className="kv-item">
                                  <span className="kv-label">Activity ID</span>
                                  <span
                                    className="kv-value mono"
                                    style={{ fontSize: 12 }}
                                  >
                                    {item.id}
                                  </span>
                                </div>
                                {txId ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Transaction ID</span>
                                    <span
                                      className="kv-value mono"
                                      style={{ fontSize: 12 }}
                                    >
                                      {txId}
                                    </span>
                                  </div>
                                ) : null}
                                {targetTxId ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Target tx ID</span>
                                    <span
                                      className="kv-value mono"
                                      style={{ fontSize: 12 }}
                                    >
                                      {targetTxId}
                                    </span>
                                  </div>
                                ) : null}
                                {receiptHash ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Receipt / payload hash</span>
                                    <span
                                      className="kv-value mono"
                                      style={{ fontSize: 12, wordBreak: 'break-all' }}
                                    >
                                      {receiptHash}
                                    </span>
                                  </div>
                                ) : null}
                                {item.lease_id ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Lease ID</span>
                                    <span
                                      className="kv-value mono"
                                      style={{ fontSize: 12 }}
                                    >
                                      {item.lease_id}
                                    </span>
                                  </div>
                                ) : null}
                                {item.dispute_id ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Dispute ID</span>
                                    <span
                                      className="kv-value mono"
                                      style={{ fontSize: 12 }}
                                    >
                                      {item.dispute_id}
                                    </span>
                                  </div>
                                ) : null}
                                {reasonText ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Reason / code</span>
                                    <span
                                      className="kv-value mono"
                                      style={{ fontSize: 12 }}
                                    >
                                      {reasonText}
                                    </span>
                                  </div>
                                ) : null}
                                {dismissalKind ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Dismissal kind</span>
                                    <span className="kv-value">
                                      <span
                                        className={dismissalKindBadgeClass(dismissalKind)}
                                      >
                                        {dismissalKind}
                                      </span>
                                    </span>
                                  </div>
                                ) : null}
                                {rejectionScope ? (
                                  <div className="kv-item">
                                    <span className="kv-label">Rejection scope</span>
                                    <span className="kv-value">
                                      <span className="badge badge-tainted mono">
                                        {rejectionScope}
                                      </span>
                                    </span>
                                  </div>
                                ) : null}
                              </div>

                              {resolutionTxIds.length > 0 ? (
                                <div className="ops-stack-sm">
                                  <span className="kv-label">Resolution transactions</span>
                                  <div className="ops-pill-list">
                                    {resolutionTxIds.map((rtx) => (
                                      <span key={rtx} className="badge mono">
                                        {rtx}
                                      </span>
                                    ))}
                                  </div>
                                </div>
                              ) : null}

                              {configDiffs.length > 0 ? (
                                <div className="ops-stack-sm">
                                  <h3 className="ops-section-heading">
                                    Configuration diff
                                  </h3>
                                  <div className="table-wrap">
                                    <table className="ops-diff-table">
                                      <thead>
                                        <tr>
                                          <th style={{ width: '24%' }}>Field</th>
                                          <th style={{ width: '38%' }}>Before</th>
                                          <th style={{ width: '38%' }}>After</th>
                                        </tr>
                                      </thead>
                                      <tbody>
                                        {configDiffs.map((row) => (
                                          <tr key={row.field}>
                                            <td>{row.field}</td>
                                            <td className="ops-diff-before">
                                              {row.before}
                                            </td>
                                            <td className="ops-diff-after">
                                              {row.after}
                                            </td>
                                          </tr>
                                        ))}
                                      </tbody>
                                    </table>
                                  </div>
                                </div>
                              ) : null}

                              <div className="ops-stack-sm">
                                <span className="kv-label">Structured event details</span>
                                <pre className="code-block">
                                  {JSON.stringify(item.details ?? {}, null, 2)}
                                </pre>
                              </div>

                              {(item.node_id || item.direction_id) && (
                                <div className="ops-row-inline">
                                  {item.node_id ? (
                                    <button
                                      type="button"
                                      className="btn btn-xs btn-primary"
                                      onClick={() =>
                                        openNodeInspector(
                                          item.node_id!,
                                          item.direction_id,
                                        )
                                      }
                                    >
                                      Open node in graph
                                    </button>
                                  ) : null}
                                  {item.direction_id ? (
                                    <button
                                      type="button"
                                      className="btn btn-xs"
                                      onClick={() =>
                                        selectDirection(item.direction_id!, true)
                                      }
                                    >
                                      Open direction graph
                                    </button>
                                  ) : null}
                                </div>
                              )}
                            </div>
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div className="ops-table-footer">
          <span className="tabular">
            Showing {items.length} audit entr{items.length === 1 ? 'y' : 'ies'}
          </span>
          {nextCursor ? (
            <button
              type="button"
              className="btn btn-sm"
              disabled={loadingMore}
              onClick={() => void loadActivity(nextCursor, true)}
            >
              {loadingMore ? 'Loading…' : 'Load more'}
            </button>
          ) : null}
        </div>
      </section>
    </>
  );
}
