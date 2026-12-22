import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Clock,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
} from 'lucide-react';
import { useConnection } from '../state/connection';
import { LeaseStatusBadge } from '../components/StageBadge';
import { AuthRequiredState } from '../components/ops/AuthRequiredState';
import {
  extractErrorMessage,
  formatCountdown,
  formatDuration,
  formatRelativeTime,
  formatTimestamp,
  formatWorkKind,
  shortId,
  useLiveNow,
} from '../components/ops/format';
import type {
  ActivityItem,
  ActorSummary,
  FrictionKind,
  FrictionSsePayload,
  LeaseStatus,
  LeaseSummary,
  WorkKind,
} from '../api/types';
import '../components/ops/ops.css';

const WORK_KINDS: readonly WorkKind[] = [
  'SEMANTIC_AUDIT',
  'EVIDENCE_RUN',
  'ACCEPTANCE_REVIEW',
  'DISPUTE_REVIEW',
  'REPIN_REVIEW',
];

const LEASE_STATUSES: readonly { value: LeaseStatus | ''; label: string }[] = [
  { value: '', label: 'All' },
  { value: 'active', label: 'Active' },
  { value: 'completed', label: 'Completed' },
  { value: 'invalidated', label: 'Invalidated' },
  { value: 'expired', label: 'Expired' },
];

const NOTABLE_ERROR_CODES = new Set<string>([
  'SELF_ATTESTATION_FORBIDDEN',
  'STAGE_INVALIDATED',
  'SCHEMA_VALIDATION_FAILED',
  'APPEAL_COOLDOWN_ACTIVE',
  'RATE_LIMITED',
  'LEASE_EXPIRED',
  'PARENT_TAINTED',
  'VOID_LIMIT_REACHED',
]);

interface FrictionRow {
  id: string;
  timestamp: number;
  frictionKind: FrictionKind;
  actorId: string | null;
  method: string | null;
  path: string | null;
  statusCode: number | null;
  errorCode: string | null;
  message: string;
  directionId: string | null;
  nodeId: string | null;
  leaseId: string | null;
  retryAfterSec: number | null;
  isLive?: boolean;
}

function readString(obj: Record<string, unknown>, key: string): string | null {
  const val = obj[key];
  return typeof val === 'string' && val.length > 0 ? val : null;
}

function readNumber(obj: Record<string, unknown>, key: string): number | null {
  const val = obj[key];
  return typeof val === 'number' && Number.isFinite(val) ? val : null;
}

function normalizeFrictionActivity(item: ActivityItem): FrictionRow {
  const details = (item.details ?? {}) as Record<string, unknown>;
  const rawKind = readString(details, 'friction_kind') ?? readString(details, 'kind');
  const frictionKind: FrictionKind =
    rawKind === 'lease_released' ? 'lease_released' : 'http_error';
  const statusCode = readNumber(details, 'status_code');
  const errorCode = readString(details, 'error_code');
  const method = readString(details, 'method');
  const path = readString(details, 'path');
  const retryAfterSec = readNumber(details, 'retry_after_sec');
  const message =
    readString(details, 'message') ??
    readString(details, 'reason') ??
    item.summary;

  return {
    id: item.id,
    timestamp: item.timestamp,
    frictionKind,
    actorId: item.actor_id,
    method,
    path,
    statusCode,
    errorCode,
    message,
    directionId: item.direction_id,
    nodeId: item.node_id,
    leaseId: item.lease_id,
    retryAfterSec,
  };
}

function normalizeFrictionSse(evt: FrictionSsePayload): FrictionRow {
  return {
    id: evt.id,
    timestamp: evt.timestamp,
    frictionKind: evt.kind,
    actorId: evt.actor_id || null,
    method: evt.method || null,
    path: evt.path || null,
    statusCode: Number.isFinite(evt.status_code) ? evt.status_code : null,
    errorCode: evt.error_code ?? null,
    message: evt.message,
    directionId: evt.direction_id ?? null,
    nodeId: evt.node_id ?? null,
    leaseId: evt.lease_id ?? null,
    retryAfterSec:
      typeof evt.retry_after_sec === 'number' && Number.isFinite(evt.retry_after_sec)
        ? evt.retry_after_sec
        : null,
    isLive: true,
  };
}

export function LeasesFrictionView() {
  const {
    client,
    health,
    isAuthenticated,
    directions,
    sseStatus,
    subscribeSse,
    testClockNow,
    clockVersion,
    effectiveNow,
    openNodeInspector,
    selectDirection,
  } = useConnection();

  const now = useLiveNow(
    effectiveNow,
    testClockNow,
    health?.test_clock_enabled === true,
  );

  // Lease filter state
  const [directionFilter, setDirectionFilter] = useState<string>('');
  const [workKindFilter, setWorkKindFilter] = useState<WorkKind | ''>('');
  const [statusFilter, setStatusFilter] = useState<LeaseStatus | ''>('');
  const [actorFilter, setActorFilter] = useState<string>('');

  // Actors list for clean actor dropdown
  const [actors, setActors] = useState<ActorSummary[]>([]);

  // Leases state
  const [leases, setLeases] = useState<LeaseSummary[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loadingLeases, setLoadingLeases] = useState<boolean>(false);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [leasesError, setLeasesError] = useState<string | null>(null);

  // Track previous statuses so newly invalidated/expired rows flash once
  const prevStatusMapRef = useRef<Map<string, LeaseStatus>>(new Map());
  const [flashedLeases, setFlashedLeases] = useState<
    Record<string, 'invalidated' | 'expired'>
  >({});

  // Friction ticker state
  const [frictionItems, setFrictionItems] = useState<FrictionRow[]>([]);
  const [loadingFriction, setLoadingFriction] = useState<boolean>(false);
  const [frictionError, setFrictionError] = useState<string | null>(null);
  const [frictionKindFilter, setFrictionKindFilter] = useState<
    'all' | FrictionKind
  >('all');
  const [scopeFrictionToFilters, setScopeFrictionToFilters] = useState<boolean>(false);

  const loadActors = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const res = await client.listActors({
        direction_id: directionFilter || undefined,
      });
      setActors(res.items);
    } catch {
      // Non-fatal: actor filter still works via text or existing list
    }
  }, [client, directionFilter, isAuthenticated]);

  const loadLeases = useCallback(
    async (cursor?: string, append = false) => {
      if (!isAuthenticated) return;
      if (append) {
        setLoadingMore(true);
      } else {
        setLoadingLeases(true);
        setLeasesError(null);
      }
      try {
        const res = await client.listLeases({
          direction_id: directionFilter || undefined,
          work_kind: workKindFilter || undefined,
          actor_id: actorFilter.trim() || undefined,
          status: statusFilter || undefined,
          cursor,
          limit: 50,
        });

        const newlyFlashed: Record<string, 'invalidated' | 'expired'> = {};
        const prevMap = prevStatusMapRef.current;
        for (const item of res.items) {
          const prev = prevMap.get(item.lease_id);
          if (
            prev !== undefined &&
            prev !== item.status &&
            (item.status === 'invalidated' || item.status === 'expired')
          ) {
            newlyFlashed[item.lease_id] = item.status;
          }
          prevMap.set(item.lease_id, item.status);
        }

        if (Object.keys(newlyFlashed).length > 0) {
          setFlashedLeases((curr) => ({ ...curr, ...newlyFlashed }));
          window.setTimeout(() => {
            setFlashedLeases((curr) => {
              const next = { ...curr };
              for (const id of Object.keys(newlyFlashed)) {
                delete next[id];
              }
              return next;
            });
          }, 1500);
        }

        setLeases((prev) => (append ? [...prev, ...res.items] : res.items));
        setNextCursor(res.next_cursor);
      } catch (err) {
        setLeasesError(extractErrorMessage(err));
      } finally {
        setLoadingLeases(false);
        setLoadingMore(false);
      }
    },
    [
      actorFilter,
      client,
      directionFilter,
      isAuthenticated,
      statusFilter,
      workKindFilter,
    ],
  );

  const loadFriction = useCallback(async () => {
    if (!isAuthenticated) return;
    setLoadingFriction(true);
    setFrictionError(null);
    try {
      const res = await client.listActivity({
        kinds: ['friction'],
        order: 'desc',
        limit: 80,
      });
      setFrictionItems(res.items.map(normalizeFrictionActivity));
    } catch (err) {
      setFrictionError(extractErrorMessage(err));
    } finally {
      setLoadingFriction(false);
    }
  }, [client, isAuthenticated]);

  useEffect(() => {
    void loadActors();
  }, [loadActors, clockVersion]);

  useEffect(() => {
    void loadLeases();
  }, [loadLeases, clockVersion]);

  useEffect(() => {
    void loadFriction();
  }, [loadFriction, clockVersion]);

  // Subscribe to SSE for live friction prepend and debounced lease refresh
  useEffect(() => {
    if (!isAuthenticated) return;
    let refreshTimer: number | null = null;
    const scheduleLeaseRefresh = () => {
      if (refreshTimer !== null) {
        window.clearTimeout(refreshTimer);
      }
      refreshTimer = window.setTimeout(() => {
        refreshTimer = null;
        void loadLeases();
      }, 220);
    };

    const unsubscribe = subscribeSse((evt) => {
      if (evt.type === 'friction') {
        const nextRow = normalizeFrictionSse(evt.data);
        setFrictionItems((prev) => {
          if (prev.some((item) => item.id === nextRow.id)) {
            return prev;
          }
          return [nextRow, ...prev].slice(0, 200);
        });
        if (evt.data.kind === 'lease_released') {
          scheduleLeaseRefresh();
        }
      } else if (evt.type === 'domain') {
        scheduleLeaseRefresh();
      }
    });

    return () => {
      unsubscribe();
      if (refreshTimer !== null) {
        window.clearTimeout(refreshTimer);
      }
    };
  }, [isAuthenticated, loadLeases, subscribeSse]);

  const leaseStats = useMemo(() => {
    let active = 0;
    let invalidated = 0;
    let expired = 0;
    let completed = 0;
    for (const l of leases) {
      if (l.status === 'active') active += 1;
      else if (l.status === 'invalidated') invalidated += 1;
      else if (l.status === 'expired') expired += 1;
      else if (l.status === 'completed') completed += 1;
    }
    return { active, invalidated, expired, completed };
  }, [leases]);

  const visibleFriction = useMemo(() => {
    return frictionItems.filter((item) => {
      if (frictionKindFilter !== 'all' && item.frictionKind !== frictionKindFilter) {
        return false;
      }
      if (scopeFrictionToFilters) {
        if (directionFilter && item.directionId !== directionFilter) return false;
        if (actorFilter.trim() && item.actorId !== actorFilter.trim()) return false;
      }
      return true;
    });
  }, [
    actorFilter,
    directionFilter,
    frictionItems,
    frictionKindFilter,
    scopeFrictionToFilters,
  ]);

  const frictionCounts = useMemo(() => {
    let errors = 0;
    let releases = 0;
    for (const item of frictionItems) {
      if (item.frictionKind === 'lease_released') releases += 1;
      else errors += 1;
    }
    return { errors, releases };
  }, [frictionItems]);

  if (!isAuthenticated) {
    return (
      <>
        <div className="view-header">
          <div>
            <h1 className="view-title">Leases and swarm friction</h1>
            <p className="view-description">
              Live worker leases with TTL countdowns alongside rejected 4xx requests and
              lease surrender events
            </p>
          </div>
        </div>
        <AuthRequiredState
          title="Authentication required for lease telemetry"
          description="Sign in with any valid AVGRS bearer token to inspect active worker leases and the live swarm friction feed."
        />
      </>
    );
  }

  return (
    <>
      <div className="view-header">
        <div>
          <h1 className="view-title">Leases and swarm friction</h1>
          <p className="view-description">
            Live worker leases with TTL and stage-deadline countdowns paired with rejected
            4xx protocol errors and lease surrenders
          </p>
        </div>
        <div className="view-actions">
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              void loadLeases();
              void loadFriction();
              void loadActors();
            }}
            disabled={loadingLeases || loadingFriction}
          >
            <RefreshCw size={16} strokeWidth={1.5} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

      <div className="stat-row">
        <div className="stat-tile">
          <span className="stat-label">Active leases</span>
          <span className="stat-value">{leaseStats.active}</span>
          <span className="stat-meta">{leases.length} loaded in current filter</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Invalidated</span>
          <span className="stat-value">{leaseStats.invalidated}</span>
          <span className="stat-meta">Cancelled by taint or stage change</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Expired leases</span>
          <span className="stat-value">{leaseStats.expired}</span>
          <span className="stat-meta">{leaseStats.completed} completed</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Swarm friction</span>
          <span className="stat-value">{frictionItems.length}</span>
          <span className="stat-meta">
            {frictionCounts.errors} errors, {frictionCounts.releases} releases
          </span>
        </div>
      </div>

      <div className="ops-split-leases">
        {/* Left: Leases Table */}
        <section className="panel" aria-label="Worker leases">
          <div className="panel-header">
            <div>
              <h2 className="panel-title">Worker leases</h2>
              <p className="panel-subtitle">
                Read-only lease ledger (claim tokens are never exposed)
              </p>
            </div>
            <div className="segmented" role="tablist" aria-label="Lease status filter">
              {LEASE_STATUSES.map((opt) => (
                <button
                  key={opt.value || 'all'}
                  type="button"
                  role="tab"
                  aria-selected={statusFilter === opt.value}
                  className={`segmented-btn ${statusFilter === opt.value ? 'active' : ''}`}
                  onClick={() => setStatusFilter(opt.value)}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>

          <div className="ops-filter-bar">
            <div className="ops-filter-group">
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

              <label className="ops-filter-field">
                <span className="ops-filter-label">Work kind</span>
                <select
                  className="select select-sm"
                  value={workKindFilter}
                  onChange={(e) => setWorkKindFilter(e.target.value as WorkKind | '')}
                >
                  <option value="">All work kinds</option>
                  {WORK_KINDS.map((wk) => (
                    <option key={wk} value={wk}>
                      {formatWorkKind(wk)}
                    </option>
                  ))}
                </select>
              </label>

              <label className="ops-filter-field">
                <span className="ops-filter-label">Actor</span>
                <select
                  className="select select-sm"
                  value={actorFilter}
                  onChange={(e) => setActorFilter(e.target.value)}
                >
                  <option value="">All actors</option>
                  {actors.map((a) => (
                    <option key={a.actor_id} value={a.actor_id}>
                      {a.actor_id} ({a.lease_count} leases)
                    </option>
                  ))}
                </select>
              </label>
            </div>

            {(directionFilter || workKindFilter || statusFilter || actorFilter) && (
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={() => {
                  setDirectionFilter('');
                  setWorkKindFilter('');
                  setStatusFilter('');
                  setActorFilter('');
                }}
              >
                Clear filters
              </button>
            )}
          </div>

          {leasesError ? (
            <div className="panel-body-compact">
              <div className="banner banner-error" role="alert">
                <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                <span>{leasesError}</span>
              </div>
            </div>
          ) : null}

          <div className="panel-scroll" tabIndex={0} role="region" aria-label="Worker lease rows">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Status</th>
                  <th>Work kind</th>
                  <th>Node and direction</th>
                  <th>Worker and actor</th>
                  <th>Pinned tx</th>
                  <th className="num">Lease TTL</th>
                  <th className="num">Stage deadline</th>
                </tr>
              </thead>
              <tbody>
                {loadingLeases && leases.length === 0 ? (
                  <tr>
                    <td colSpan={7}>
                      <div className="empty-state">
                        <p className="empty-state-body">Loading leases…</p>
                      </div>
                    </td>
                  </tr>
                ) : leases.length === 0 ? (
                  <tr>
                    <td colSpan={7}>
                      <div className="empty-state">
                        <Clock
                          size={18}
                          strokeWidth={1.5}
                          className="text-muted"
                          aria-hidden="true"
                        />
                        <p className="empty-state-title">No matching leases</p>
                        <p className="empty-state-body">
                          Leases appear here as workers claim semantic audits, evidence
                          runs, acceptance reviews, or dispute adjudications.
                        </p>
                      </div>
                    </td>
                  </tr>
                ) : (
                  leases.map((lease) => {
                    const leaseCd = formatCountdown(lease.lease_until, now);
                    const stageCd = formatCountdown(lease.stage_deadline, now);
                    const flash = flashedLeases[lease.lease_id];
                    const rowClasses = [
                      lease.status === 'invalidated' ? 'ops-row-invalidated' : '',
                      lease.status === 'expired' ? 'ops-row-expired' : '',
                      flash === 'invalidated' ? 'ops-flash-invalidated' : '',
                      flash === 'expired' ? 'ops-flash-expired' : '',
                    ]
                      .filter(Boolean)
                      .join(' ');

                    return (
                      <tr key={lease.lease_id} className={rowClasses}>
                        <td>
                          <div className="ops-stack-sm" style={{ gap: 4 }}>
                            <LeaseStatusBadge status={lease.status} />
                            {lease.invalidated_at !== null ? (
                              <span
                                className="mono text-muted"
                                style={{ fontSize: 11 }}
                                title={`Invalidated at ${formatTimestamp(lease.invalidated_at)}`}
                              >
                                {formatRelativeTime(lease.invalidated_at, now)}
                              </span>
                            ) : null}
                          </div>
                        </td>
                        <td>
                          <div className="ops-stack-sm" style={{ gap: 2 }}>
                            <span style={{ fontWeight: 500 }}>
                              {formatWorkKind(lease.work_kind)}
                            </span>
                            {lease.dispute_id ? (
                              <span
                                className="mono text-muted"
                                style={{ fontSize: 11.5 }}
                                title={lease.dispute_id}
                              >
                                dispute {shortId(lease.dispute_id, 10)}
                              </span>
                            ) : (
                              <span
                                className="mono text-muted"
                                style={{ fontSize: 11.5 }}
                                title={lease.lease_id}
                              >
                                {shortId(lease.lease_id, 10)}
                              </span>
                            )}
                          </div>
                        </td>
                        <td>
                          <div className="ops-stack-sm" style={{ gap: 2 }}>
                            <button
                              type="button"
                              className="link-btn"
                              title={`Inspect node ${lease.node_id}`}
                              onClick={() =>
                                openNodeInspector(lease.node_id, lease.direction_id)
                              }
                            >
                              {shortId(lease.node_id, 14)}
                            </button>
                            <button
                              type="button"
                              className="link-btn text-muted"
                              style={{ color: 'var(--text-secondary)', fontSize: 11.5 }}
                              title={`Open direction ${lease.direction_id}`}
                              onClick={() => selectDirection(lease.direction_id, true)}
                            >
                              {lease.direction_id}
                            </button>
                          </div>
                        </td>
                        <td>
                          <div className="ops-stack-sm" style={{ gap: 2 }}>
                            <span
                              className="mono"
                              style={{ fontSize: 12.5 }}
                              title={lease.worker_id}
                            >
                              {shortId(lease.worker_id, 18)}
                            </span>
                            <span
                              className="text-muted"
                              style={{ fontSize: 12 }}
                              title={lease.actor_id}
                            >
                              {lease.actor_id}
                            </span>
                          </div>
                        </td>
                        <td>
                          <span
                            className="mono text-secondary"
                            style={{ fontSize: 12 }}
                            title={lease.pinned_tx_id}
                          >
                            {shortId(lease.pinned_tx_id, 12)}
                          </span>
                        </td>
                        <td className="num">
                          {lease.status === 'active' ? (
                            <span
                              className={`ops-countdown ops-countdown-${leaseCd.urgency}`}
                              title={`Lease until ${formatTimestamp(lease.lease_until)}`}
                            >
                              {leaseCd.label}
                            </span>
                          ) : (
                            <span
                              className="ops-countdown ops-countdown-muted"
                              title={`Lease until ${formatTimestamp(lease.lease_until)}`}
                            >
                              {formatRelativeTime(lease.lease_until, now)}
                            </span>
                          )}
                        </td>
                        <td className="num">
                          {lease.stage_deadline !== null ? (
                            <span
                              className={`ops-countdown ${
                                lease.status === 'active'
                                  ? `ops-countdown-${stageCd.urgency}`
                                  : 'ops-countdown-muted'
                              }`}
                              title={`Stage deadline ${formatTimestamp(lease.stage_deadline)}`}
                            >
                              {lease.status === 'active'
                                ? stageCd.label
                                : formatRelativeTime(lease.stage_deadline, now)}
                            </span>
                          ) : (
                            <span className="ops-countdown ops-countdown-muted">—</span>
                          )}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>

          <div className="ops-table-footer">
            <span className="tabular">
              Showing {leases.length} lease{leases.length === 1 ? '' : 's'}
            </span>
            {nextCursor ? (
              <button
                type="button"
                className="btn btn-sm"
                disabled={loadingMore}
                onClick={() => void loadLeases(nextCursor, true)}
              >
                {loadingMore ? 'Loading…' : 'Load more'}
              </button>
            ) : null}
          </div>
        </section>

        {/* Right: Swarm Friction Ticker */}
        <section className="panel" aria-label="Swarm friction ticker">
          <div className="panel-header">
            <div>
              <h2 className="panel-title">Swarm friction ticker</h2>
              <p className="panel-subtitle">
                Live 4xx rejections and worker lease releases
              </p>
            </div>
            <span className="sse-pill">
              <span
                className={`status-dot ${
                  sseStatus === 'connected'
                    ? 'ok'
                    : sseStatus === 'reconnecting' || sseStatus === 'connecting'
                      ? 'warn'
                      : 'error'
                }`}
              />
              <span>{sseStatus === 'connected' ? 'Live' : sseStatus}</span>
            </span>
          </div>

          <div className="ops-filter-bar">
            <div className="segmented" role="tablist" aria-label="Friction kind filter">
              <button
                type="button"
                role="tab"
                aria-selected={frictionKindFilter === 'all'}
                className={`segmented-btn ${frictionKindFilter === 'all' ? 'active' : ''}`}
                onClick={() => setFrictionKindFilter('all')}
              >
                All
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={frictionKindFilter === 'http_error'}
                className={`segmented-btn ${
                  frictionKindFilter === 'http_error' ? 'active' : ''
                }`}
                onClick={() => setFrictionKindFilter('http_error')}
              >
                4xx errors
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={frictionKindFilter === 'lease_released'}
                className={`segmented-btn ${
                  frictionKindFilter === 'lease_released' ? 'active' : ''
                }`}
                onClick={() => setFrictionKindFilter('lease_released')}
              >
                Releases
              </button>
            </div>

            {(directionFilter || actorFilter) && (
              <label
                className="ops-row-inline"
                style={{ fontSize: 12.5, color: 'var(--text-secondary)', cursor: 'pointer' }}
              >
                <input
                  type="checkbox"
                  checked={scopeFrictionToFilters}
                  onChange={(e) => setScopeFrictionToFilters(e.target.checked)}
                />
                <span>Match lease filters</span>
              </label>
            )}
          </div>

          {frictionError ? (
            <div className="panel-body-compact">
              <div className="banner banner-error" role="alert">
                <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                <span>{frictionError}</span>
              </div>
            </div>
          ) : null}

          {loadingFriction && frictionItems.length === 0 ? (
            <div className="empty-state">
              <p className="empty-state-body">Loading friction events…</p>
            </div>
          ) : visibleFriction.length === 0 ? (
            <div className="empty-state">
              <ShieldAlert
                size={18}
                strokeWidth={1.5}
                className="text-muted"
                aria-hidden="true"
              />
              <p className="empty-state-title">No friction recorded</p>
              <p className="empty-state-body">
                Rejected 4xx worker calls and explicit lease surrenders stream here in
                real time without writing to the ledger database.
              </p>
            </div>
          ) : (
            <div className="panel-scroll" tabIndex={0} role="region" aria-label="Swarm friction events">
              {visibleFriction.map((item) => {
                const isRelease = item.frictionKind === 'lease_released';
                const isNotable =
                  item.errorCode !== null && NOTABLE_ERROR_CODES.has(item.errorCode);

                return (
                  <article
                    key={item.id}
                    className={`ops-friction-item ${
                      isRelease ? 'ops-friction-item-release' : 'ops-friction-item-error'
                    } ${item.isLive ? 'ops-flash-new' : ''}`}
                  >
                    <div className="ops-friction-top">
                      <div className="ops-friction-code">
                        {isRelease ? (
                          <span className="badge badge-warn">
                            <RotateCcw size={16} strokeWidth={1.5} aria-hidden="true" />
                            RELEASE
                          </span>
                        ) : (
                          <>
                            {item.statusCode !== null ? (
                              <span
                                className={`badge mono ${
                                  item.statusCode === 429 || item.statusCode === 409
                                    ? 'badge-warn'
                                    : 'badge-danger'
                                }`}
                              >
                                {item.statusCode}
                              </span>
                            ) : null}
                            <span
                              className={`badge mono ${
                                isNotable ? 'badge-danger' : ''
                              }`}
                            >
                              {item.errorCode ?? 'HTTP_4XX'}
                            </span>
                          </>
                        )}
                      </div>
                      <span
                        className="mono text-muted"
                        style={{ fontSize: 11.5 }}
                        title={formatTimestamp(item.timestamp)}
                      >
                        {formatRelativeTime(item.timestamp, now)}
                      </span>
                    </div>

                    <p className="ops-friction-msg">{item.message}</p>

                    <div className="ops-friction-meta">
                      {item.actorId ? (
                        <span className="mono">{item.actorId}</span>
                      ) : null}
                      {item.method && item.path ? (
                        <span className="mono truncate" title={`${item.method} ${item.path}`}>
                          {item.method} {item.path}
                        </span>
                      ) : null}
                      {item.retryAfterSec !== null && item.retryAfterSec > 0 ? (
                        <span className="mono">
                          retry after {formatDuration(item.retryAfterSec)}
                        </span>
                      ) : null}
                      {item.nodeId ? (
                        <button
                          type="button"
                          className="link-btn"
                          style={{ fontSize: 11.5 }}
                          onClick={() =>
                            openNodeInspector(item.nodeId!, item.directionId)
                          }
                        >
                          node {shortId(item.nodeId, 10)}
                        </button>
                      ) : null}
                      {item.directionId ? (
                        <button
                          type="button"
                          className="link-btn"
                          style={{
                            fontSize: 11.5,
                            color: 'var(--text-secondary)',
                          }}
                          onClick={() => selectDirection(item.directionId!, true)}
                        >
                          {item.directionId}
                        </button>
                      ) : null}
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>
      </div>
    </>
  );
}
