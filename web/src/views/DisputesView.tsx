import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  GitCommitHorizontal,
  RefreshCw,
  Scale,
} from 'lucide-react';
import { useConnection } from '../state/connection';
import { DisputeStatusBadge } from '../components/StageBadge';
import { AuthRequiredState } from '../components/ops/AuthRequiredState';
import { BlastRadiusPanel } from '../components/ops/BlastRadiusPanel';
import {
  RepinAdjudicationPanel,
  RepinStatusBadge,
} from '../components/ops/RepinAdjudicationPanel';
import {
  extractErrorMessage,
  formatCountdown,
  formatRelativeTime,
  formatTimestamp,
  shortId,
  useLiveNow,
} from '../components/ops/format';
import type {
  DisputeResponse,
  DisputeStatus,
  RepinResponse,
  RepinStatus,
} from '../api/types';
import '../components/ops/ops.css';

type QueueMode = 'disputes' | 'repins';

const DISPUTE_STATUSES: readonly { value: DisputeStatus | ''; label: string }[] = [
  { value: '', label: 'All' },
  { value: 'OPEN', label: 'Open' },
  { value: 'UPHELD_ROLLBACK', label: 'Upheld rollback' },
  { value: 'UPHELD_KILL', label: 'Upheld kill' },
  { value: 'DISMISSED', label: 'Dismissed' },
  { value: 'SUPERSEDED', label: 'Superseded' },
  { value: 'EXPIRED', label: 'Expired' },
];

const REPIN_STATUSES: readonly { value: RepinStatus | ''; label: string }[] = [
  { value: '', label: 'All' },
  { value: 'OPEN', label: 'Open' },
  { value: 'APPROVED', label: 'Approved' },
  { value: 'DENIED', label: 'Denied' },
  { value: 'EXPIRED', label: 'Expired' },
  { value: 'SUPERSEDED', label: 'Superseded' },
];

export function DisputesView() {
  const {
    client,
    health,
    isAuthenticated,
    directions,
    canAdjudicateDispute,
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

  const [mode, setMode] = useState<QueueMode>('disputes');

  // --- Disputes state ---
  const [statusFilter, setStatusFilter] = useState<DisputeStatus | ''>('');
  const [directionFilter, setDirectionFilter] = useState<string>('');

  const [disputes, setDisputes] = useState<DisputeResponse[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  const [selectedDisputeId, setSelectedDisputeId] = useState<string | null>(null);

  // --- Re-pins state ---
  const [repinDirectionFilter, setRepinDirectionFilter] = useState<string>('');
  const [repinStatusFilter, setRepinStatusFilter] = useState<RepinStatus | ''>('');
  const [repinNodeFilter, setRepinNodeFilter] = useState<string>('');

  const [repins, setRepins] = useState<RepinResponse[]>([]);
  const [repinNextCursor, setRepinNextCursor] = useState<string | null>(null);
  const [repinLoading, setRepinLoading] = useState<boolean>(false);
  const [repinLoadingMore, setRepinLoadingMore] = useState<boolean>(false);
  const [repinError, setRepinError] = useState<string | null>(null);
  const [selectedRepinId, setSelectedRepinId] = useState<string | null>(null);
  const [openRepinBadgeCount, setOpenRepinBadgeCount] = useState<number | null>(null);

  const loadDisputes = useCallback(
    async (cursor?: string, append = false) => {
      if (append) {
        setLoadingMore(true);
      } else {
        setLoading(true);
        setError(null);
      }
      try {
        const res = await client.listDisputes({
          direction_id: directionFilter || undefined,
          status: statusFilter || undefined,
          cursor,
          limit: 50,
        });
        setDisputes((prev) => {
          const next = append ? [...prev, ...res.items] : res.items;
          setSelectedDisputeId((curr) => {
            if (curr && next.some((d) => d.dispute_id === curr)) {
              return curr;
            }
            const firstOpen = next.find((d) => d.status === 'OPEN');
            return firstOpen?.dispute_id ?? next[0]?.dispute_id ?? null;
          });
          return next;
        });
        setNextCursor(res.next_cursor);
      } catch (err) {
        setError(extractErrorMessage(err));
      } finally {
        setLoading(false);
        setLoadingMore(false);
      }
    },
    [client, directionFilter, statusFilter],
  );

  const refreshOpenRepinBadge = useCallback(async () => {
    if (!isAuthenticated) {
      setOpenRepinBadgeCount(null);
      return;
    }
    try {
      const res = await client.listAllRepins({ status: 'OPEN', limit: 50 });
      setOpenRepinBadgeCount(res.items.length);
    } catch {
      // Non-fatal; leave badge unchanged if unavailable
    }
  }, [client, isAuthenticated]);

  const loadRepins = useCallback(
    async (cursor?: string, append = false) => {
      if (!isAuthenticated) {
        setRepins([]);
        setRepinNextCursor(null);
        setSelectedRepinId(null);
        setRepinError(null);
        return;
      }
      if (append) {
        setRepinLoadingMore(true);
      } else {
        setRepinLoading(true);
        setRepinError(null);
      }
      try {
        const trimmedNodeId = repinNodeFilter.trim();
        const res = await client.listAllRepins({
          direction_id: repinDirectionFilter || undefined,
          status: repinStatusFilter || undefined,
          node_id: trimmedNodeId || undefined,
          cursor,
          limit: 50,
        });
        setRepins((prev) => {
          const next = append ? [...prev, ...res.items] : res.items;
          setSelectedRepinId((curr) => {
            if (curr && next.some((r) => r.repin_id === curr)) {
              return curr;
            }
            const firstOpen = next.find((r) => r.status === 'OPEN');
            return firstOpen?.repin_id ?? next[0]?.repin_id ?? null;
          });
          if (!repinDirectionFilter && !repinStatusFilter && !trimmedNodeId && !append) {
            setOpenRepinBadgeCount(next.filter((r) => r.status === 'OPEN').length);
          }
          return next;
        });
        setRepinNextCursor(res.next_cursor);
        if (repinDirectionFilter || repinStatusFilter || trimmedNodeId) {
          void refreshOpenRepinBadge();
        }
      } catch (err) {
        setRepinError(extractErrorMessage(err));
      } finally {
        setRepinLoading(false);
        setRepinLoadingMore(false);
      }
    },
    [
      client,
      isAuthenticated,
      repinDirectionFilter,
      repinNodeFilter,
      repinStatusFilter,
      refreshOpenRepinBadge,
    ],
  );

  useEffect(() => {
    void loadDisputes();
  }, [loadDisputes, clockVersion]);

  useEffect(() => {
    if (mode === 'repins') {
      void loadRepins();
    } else {
      void refreshOpenRepinBadge();
    }
  }, [mode, loadRepins, refreshOpenRepinBadge, clockVersion]);

  useEffect(() => {
    let refreshTimer: number | null = null;
    const unsubscribe = subscribeSse((evt) => {
      if (evt.type === 'domain') {
        if (refreshTimer !== null) window.clearTimeout(refreshTimer);
        refreshTimer = window.setTimeout(() => {
          refreshTimer = null;
          void loadDisputes();
          if (mode === 'repins') {
            void loadRepins();
          } else {
            void refreshOpenRepinBadge();
          }
        }, 250);
      }
    });
    return () => {
      unsubscribe();
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
    };
  }, [loadDisputes, loadRepins, mode, refreshOpenRepinBadge, subscribeSse]);

  const selectedDispute = useMemo(
    () => disputes.find((d) => d.dispute_id === selectedDisputeId) ?? null,
    [disputes, selectedDisputeId],
  );

  const selectedRepin = useMemo(
    () => repins.find((r) => r.repin_id === selectedRepinId) ?? null,
    [repins, selectedRepinId],
  );

  const stats = useMemo(() => {
    let open = 0;
    let upheld = 0;
    let closedOther = 0;
    for (const d of disputes) {
      if (d.status === 'OPEN') open += 1;
      else if (d.status === 'UPHELD_ROLLBACK' || d.status === 'UPHELD_KILL') upheld += 1;
      else closedOther += 1;
    }
    return { open, upheld, closedOther };
  }, [disputes]);

  const repinStats = useMemo(() => {
    let open = 0;
    let approved = 0;
    let denied = 0;
    let expiredOrSuperseded = 0;
    for (const r of repins) {
      if (r.status === 'OPEN') open += 1;
      else if (r.status === 'APPROVED') approved += 1;
      else if (r.status === 'DENIED') denied += 1;
      else expiredOrSuperseded += 1;
    }
    return { open, approved, denied, expiredOrSuperseded };
  }, [repins]);

  const handleSelectDisputeById = useCallback(
    async (disputeId: string) => {
      if (disputes.some((d) => d.dispute_id === disputeId)) {
        setSelectedDisputeId(disputeId);
        return;
      }
      try {
        const fetched = await client.getDispute(disputeId);
        setDisputes((prev) =>
          prev.some((d) => d.dispute_id === fetched.dispute_id)
            ? prev
            : [fetched, ...prev],
        );
        setSelectedDisputeId(fetched.dispute_id);
      } catch {
        // Ignore if dispute cannot be fetched
      }
    },
    [client, disputes],
  );

  const handleSelectRepinById = useCallback(
    async (repinId: string) => {
      if (repins.some((r) => r.repin_id === repinId)) {
        setSelectedRepinId(repinId);
        return;
      }
      try {
        const res = await client.listAllRepins({ limit: 50 });
        const found = res.items.find((r) => r.repin_id === repinId);
        if (found) {
          setRepins((prev) =>
            prev.some((r) => r.repin_id === found.repin_id) ? prev : [found, ...prev],
          );
          setSelectedRepinId(found.repin_id);
        }
      } catch {
        // Ignore if re-pin cannot be fetched
      }
    },
    [client, repins],
  );

  const hasArbiterAccess = canAdjudicateDispute(directionFilter || undefined);

  return (
    <>
      <div className="view-header">
        <div>
          <h1 className="view-title">
            {mode === 'disputes' ? 'Dispute pool' : 'Structural re-pin queue'}
          </h1>
          <p className="view-description">
            {mode === 'disputes'
              ? 'Inspect contested transactions, preview transitive taint blast radius on descendants, and adjudicate open disputes'
              : 'Review parent re-pin proposals for tainted descendants, verify semantic compatibility, and adjudicate REPIN_REVIEW leases'}
          </p>
        </div>
        <div className="view-actions">
          <div className="segmented" role="tablist" aria-label="Disputes and re-pin queue">
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'disputes'}
              className={`segmented-btn ${mode === 'disputes' ? 'active' : ''}`}
              onClick={() => setMode('disputes')}
            >
              Disputes
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'repins'}
              className={`segmented-btn ${mode === 'repins' ? 'active' : ''}`}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
              onClick={() => setMode('repins')}
            >
              <span>Re-pin queue</span>
              {openRepinBadgeCount !== null && openRepinBadgeCount > 0 ? (
                <span
                  className="badge badge-warn tabular"
                  style={{ height: 18, padding: '0 6px', fontSize: 11 }}
                >
                  {openRepinBadgeCount}
                </span>
              ) : null}
            </button>
          </div>

          <button
            type="button"
            className="btn btn-sm"
            onClick={() =>
              mode === 'disputes' ? void loadDisputes() : void loadRepins()
            }
            disabled={mode === 'disputes' ? loading : repinLoading}
          >
            <RefreshCw size={16} strokeWidth={1.5} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

      {mode === 'disputes' ? (
        <>
          <div className="stat-row">
            <div className="stat-tile">
              <span className="stat-label">Open disputes</span>
              <span className="stat-value">{stats.open}</span>
              <span className="stat-meta">Awaiting arbiter verdict</span>
            </div>
            <div className="stat-tile">
              <span className="stat-label">Upheld</span>
              <span className="stat-value">{stats.upheld}</span>
              <span className="stat-meta">Rollback or permanent kill</span>
            </div>
            <div className="stat-tile">
              <span className="stat-label">Closed without rollback</span>
              <span className="stat-value">{stats.closedOther}</span>
              <span className="stat-meta">Dismissed, superseded, or expired</span>
            </div>
            <div className="stat-tile">
              <span className="stat-label">Adjudication access</span>
              <span className="stat-value" style={{ fontSize: 16 }}>
                {hasArbiterAccess ? 'Authorized' : 'Read-only'}
              </span>
              <span className="stat-meta">
                {hasArbiterAccess
                  ? 'Can claim and submit verdicts'
                  : 'Requires Arbiter or Admin role'}
              </span>
            </div>
          </div>

          <div className="ops-split-disputes">
            {/* Left: Disputes Table */}
            <section className="panel" aria-label="Disputes list">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">Disputes</h2>
                  <p className="panel-subtitle">
                    Select any row to inspect metadata or preview blast radius
                  </p>
                </div>
              </div>

              <div className="ops-filter-bar">
                <div className="ops-filter-group">
                  <label className="ops-filter-field">
                    <span className="ops-filter-label">Status</span>
                    <select
                      className="select select-sm"
                      value={statusFilter}
                      onChange={(e) => setStatusFilter(e.target.value as DisputeStatus | '')}
                    >
                      {DISPUTE_STATUSES.map((opt) => (
                        <option key={opt.value || 'all'} value={opt.value}>
                          {opt.label}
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
                </div>

                {(statusFilter || directionFilter) && (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => {
                      setStatusFilter('');
                      setDirectionFilter('');
                    }}
                  >
                    Clear filters
                  </button>
                )}
              </div>

              {error ? (
                <div className="panel-body-compact">
                  <div className="banner banner-error" role="alert">
                    <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                    <span>{error}</span>
                  </div>
                </div>
              ) : null}

              <div className="panel-scroll" tabIndex={0} role="region" aria-label="Dispute rows">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Status</th>
                      <th>Node and direction</th>
                      <th>Target tx</th>
                      <th>Reason</th>
                      <th>Opened by</th>
                      <th className="num">Expires / resolved</th>
                    </tr>
                  </thead>
                  <tbody>
                    {loading && disputes.length === 0 ? (
                      <tr>
                        <td colSpan={6}>
                          <div className="empty-state">
                            <p className="empty-state-body">Loading disputes…</p>
                          </div>
                        </td>
                      </tr>
                    ) : disputes.length === 0 ? (
                      <tr>
                        <td colSpan={6}>
                          <div className="empty-state">
                            <Scale
                              size={18}
                              strokeWidth={1.5}
                              className="text-muted"
                              aria-hidden="true"
                            />
                            <p className="empty-state-title">No disputes found</p>
                            <p className="empty-state-body">
                              Disputes opened against stage transactions appear here for
                              blast-radius inspection and adjudication.
                            </p>
                          </div>
                        </td>
                      </tr>
                    ) : (
                      disputes.map((d) => {
                        const isSelected = d.dispute_id === selectedDisputeId;
                        const expiry = formatCountdown(d.expires_at, now);
                        return (
                          <tr
                            key={d.dispute_id}
                            className={`clickable ${isSelected ? 'selected' : ''}`}
                            onClick={() => setSelectedDisputeId(d.dispute_id)}
                          >
                            <td>
                              <DisputeStatusBadge status={d.status} />
                            </td>
                            <td>
                              <div className="ops-stack-sm" style={{ gap: 2 }}>
                                <button
                                  type="button"
                                  className="link-btn"
                                  title={`Inspect node ${d.node_id}`}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    openNodeInspector(d.node_id, d.direction_id);
                                  }}
                                >
                                  {shortId(d.node_id, 14)}
                                </button>
                                <button
                                  type="button"
                                  className="link-btn"
                                  style={{ color: 'var(--text-secondary)', fontSize: 11.5 }}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    selectDirection(d.direction_id, true);
                                  }}
                                >
                                  {d.direction_id}
                                </button>
                              </div>
                            </td>
                            <td>
                              <span
                                className="mono text-secondary"
                                style={{ fontSize: 12 }}
                                title={d.target_tx_id}
                              >
                                {shortId(d.target_tx_id, 12)}
                              </span>
                            </td>
                            <td>
                              <span
                                className="mono"
                                style={{ fontSize: 12 }}
                                title={d.rationale}
                              >
                                {d.reason_code}
                              </span>
                            </td>
                            <td>
                              <span className="mono text-muted" style={{ fontSize: 12 }}>
                                {d.opened_by ?? 'Hidden during review'}
                              </span>
                            </td>
                            <td className="num">
                              {d.status === 'OPEN' ? (
                                <span
                                  className={`ops-countdown ops-countdown-${expiry.urgency}`}
                                  title={`Expires ${formatTimestamp(d.expires_at)}`}
                                >
                                  {expiry.label}
                                </span>
                              ) : (
                                <span
                                  className="ops-countdown ops-countdown-muted"
                                  title={formatTimestamp(d.resolved_at ?? d.expires_at)}
                                >
                                  {formatRelativeTime(d.resolved_at ?? d.expires_at, now)}
                                </span>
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
                  Showing {disputes.length} dispute{disputes.length === 1 ? '' : 's'}
                </span>
                {nextCursor ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={loadingMore}
                    onClick={() => void loadDisputes(nextCursor, true)}
                  >
                    {loadingMore ? 'Loading…' : 'Load more'}
                  </button>
                ) : null}
              </div>
            </section>

            {/* Right: Blast Radius & Adjudication Panel */}
            {selectedDispute ? (
              <BlastRadiusPanel
                dispute={selectedDispute}
                onSelectDisputeById={(id) => void handleSelectDisputeById(id)}
                onAdjudicated={() => void loadDisputes()}
              />
            ) : (
              <aside className="panel" aria-label="Dispute inspection placeholder">
                <div className="empty-state">
                  <Scale
                    size={18}
                    strokeWidth={1.5}
                    className="text-muted"
                    aria-hidden="true"
                  />
                  <p className="empty-state-title">Select a dispute</p>
                  <p className="empty-state-body">
                    Choose a dispute from the pool to inspect its blast-radius preview and
                    adjudication controls.
                  </p>
                </div>
              </aside>
            )}
          </div>
        </>
      ) : !isAuthenticated ? (
        <AuthRequiredState
          title="Authentication required for re-pin queue"
          description="Sign in with a bearer token to inspect structural re-pin requests and adjudicate REPIN_REVIEW leases."
        />
      ) : (
        <>
          <div className="stat-row">
            <div className="stat-tile">
              <span className="stat-label">Open re-pins</span>
              <span className="stat-value">{repinStats.open}</span>
              <span className="stat-meta">Awaiting REPIN_REVIEW verdict</span>
            </div>
            <div className="stat-tile">
              <span className="stat-label">Approved</span>
              <span className="stat-value">{repinStats.approved}</span>
              <span className="stat-meta">Committed PARENT_REPINNED</span>
            </div>
            <div className="stat-tile">
              <span className="stat-label">Denied</span>
              <span className="stat-value">{repinStats.denied}</span>
              <span className="stat-meta">Incompatible parent drift</span>
            </div>
            <div className="stat-tile">
              <span className="stat-label">Expired / Superseded</span>
              <span className="stat-value">{repinStats.expiredOrSuperseded}</span>
              <span className="stat-meta">Closed without verdict</span>
            </div>
          </div>

          <div className="ops-split-disputes">
            {/* Left: Re-pins Table */}
            <section className="panel" aria-label="Re-pin requests list">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">Re-pin requests</h2>
                  <p className="panel-subtitle">
                    Select any row to inspect the parent pin diff and adjudicate
                  </p>
                </div>
              </div>

              <div className="ops-filter-bar">
                <div className="ops-filter-group">
                  <label className="ops-filter-field">
                    <span className="ops-filter-label">Direction</span>
                    <select
                      className="select select-sm"
                      value={repinDirectionFilter}
                      onChange={(e) => setRepinDirectionFilter(e.target.value)}
                    >
                      <option value="">All</option>
                      {directions.map((d) => (
                        <option key={d.direction_id} value={d.direction_id}>
                          {d.direction_id}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="ops-filter-field">
                    <span className="ops-filter-label">Status</span>
                    <select
                      className="select select-sm"
                      value={repinStatusFilter}
                      onChange={(e) =>
                        setRepinStatusFilter(e.target.value as RepinStatus | '')
                      }
                    >
                      {REPIN_STATUSES.map((opt) => (
                        <option key={opt.value || 'all'} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="ops-filter-field ops-filter-field-wide">
                    <span className="ops-filter-label">Node ID</span>
                    <input
                      type="text"
                      className="input input-sm mono"
                      value={repinNodeFilter}
                      onChange={(e) => setRepinNodeFilter(e.target.value)}
                      placeholder="Filter by child node_id"
                    />
                  </label>
                </div>

                <div className="ops-row-inline">
                  {(repinDirectionFilter || repinStatusFilter || repinNodeFilter) && (
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      onClick={() => {
                        setRepinDirectionFilter('');
                        setRepinStatusFilter('');
                        setRepinNodeFilter('');
                      }}
                    >
                      Clear filters
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => void loadRepins()}
                    disabled={repinLoading}
                  >
                    <RefreshCw size={14} strokeWidth={1.5} aria-hidden="true" />
                    Refresh
                  </button>
                </div>
              </div>

              {repinError ? (
                <div className="panel-body-compact">
                  <div className="banner banner-error" role="alert">
                    <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                    <span>{repinError}</span>
                  </div>
                </div>
              ) : null}

              <div
                className="panel-scroll"
                tabIndex={0}
                role="region"
                aria-label="Re-pin request rows"
              >
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Re-pin</th>
                      <th>Status</th>
                      <th>Child node</th>
                      <th>Parent node</th>
                      <th>Pin transition</th>
                      <th className="num">Expires / Resolved</th>
                    </tr>
                  </thead>
                  <tbody>
                    {repinLoading && repins.length === 0 ? (
                      <tr>
                        <td colSpan={6}>
                          <div className="empty-state">
                            <p className="empty-state-body">Loading re-pin requests…</p>
                          </div>
                        </td>
                      </tr>
                    ) : repins.length === 0 ? (
                      <tr>
                        <td colSpan={6}>
                          <div className="empty-state">
                            <GitCommitHorizontal
                              size={18}
                              strokeWidth={1.5}
                              className="text-muted"
                              aria-hidden="true"
                            />
                            <p className="empty-state-title">No re-pin requests found</p>
                            <p className="empty-state-body">
                              Structural re-pin requests submitted for tainted descendants
                              appear here for REPIN_REVIEW adjudication.
                            </p>
                          </div>
                        </td>
                      </tr>
                    ) : (
                      repins.map((r) => {
                        const isSelected = r.repin_id === selectedRepinId;
                        const expiry = formatCountdown(r.expires_at, now);
                        return (
                          <tr
                            key={r.repin_id}
                            className={`clickable ${isSelected ? 'selected' : ''}`}
                            onClick={() => setSelectedRepinId(r.repin_id)}
                          >
                            <td>
                              <div className="ops-stack-sm" style={{ gap: 2 }}>
                                <span
                                  className="mono"
                                  style={{ fontSize: 12 }}
                                  title={r.repin_id}
                                >
                                  {shortId(r.repin_id, 12)}
                                </span>
                                <button
                                  type="button"
                                  className="link-btn"
                                  style={{ color: 'var(--text-secondary)', fontSize: 11.5 }}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    selectDirection(r.direction_id, true);
                                  }}
                                >
                                  {r.direction_id}
                                </button>
                              </div>
                            </td>
                            <td>
                              <RepinStatusBadge status={r.status} />
                            </td>
                            <td>
                              <button
                                type="button"
                                className="link-btn"
                                title={`Inspect child node ${r.node_id}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  openNodeInspector(r.node_id, r.direction_id);
                                }}
                              >
                                {shortId(r.node_id, 14)}
                              </button>
                            </td>
                            <td>
                              <button
                                type="button"
                                className="link-btn"
                                title={`Inspect parent node ${r.parent_node_id}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  openNodeInspector(r.parent_node_id, r.direction_id);
                                }}
                              >
                                {shortId(r.parent_node_id, 14)}
                              </button>
                            </td>
                            <td>
                              <span
                                className="ops-row-inline mono"
                                style={{ gap: 4, fontSize: 11.5 }}
                                title={`${r.old_parent_tx_id} -> ${r.new_parent_tx_id}`}
                              >
                                <span style={{ color: 'var(--danger-fg)' }}>
                                  {shortId(r.old_parent_tx_id, 10)}
                                </span>
                                <ArrowRight
                                  size={12}
                                  strokeWidth={1.5}
                                  className="text-muted"
                                  aria-hidden="true"
                                />
                                <span style={{ color: 'var(--ok-fg)' }}>
                                  {shortId(r.new_parent_tx_id, 10)}
                                </span>
                              </span>
                            </td>
                            <td className="num">
                              {r.status === 'OPEN' ? (
                                <span
                                  className={`ops-countdown ops-countdown-${expiry.urgency}`}
                                  title={`Expires ${formatTimestamp(r.expires_at)}`}
                                >
                                  {expiry.label}
                                </span>
                              ) : (
                                <span
                                  className="ops-countdown ops-countdown-muted"
                                  title={formatTimestamp(r.resolved_at ?? r.expires_at)}
                                >
                                  {formatRelativeTime(r.resolved_at ?? r.expires_at, now)}
                                </span>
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
                  Showing {repins.length} re-pin{repins.length === 1 ? '' : 's'}
                </span>
                {repinNextCursor ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={repinLoadingMore}
                    onClick={() => void loadRepins(repinNextCursor, true)}
                  >
                    {repinLoadingMore ? 'Loading…' : 'Load more'}
                  </button>
                ) : null}
              </div>
            </section>

            {/* Right: Re-pin Adjudication Panel */}
            {selectedRepin ? (
              <RepinAdjudicationPanel
                repin={selectedRepin}
                onSelectRepinById={(id) => void handleSelectRepinById(id)}
                onResolved={() => void loadRepins()}
              />
            ) : (
              <aside className="panel" aria-label="Re-pin inspection placeholder">
                <div className="empty-state">
                  <GitCommitHorizontal
                    size={18}
                    strokeWidth={1.5}
                    className="text-muted"
                    aria-hidden="true"
                  />
                  <p className="empty-state-title">Select a re-pin request</p>
                  <p className="empty-state-body">
                    Choose a re-pin request from the queue to inspect the parent pin diff
                    and adjudication controls.
                  </p>
                </div>
              </aside>
            )}
          </div>
        </>
      )}
    </>
  );
}
