import { useCallback, useEffect, useMemo, useState } from 'react';
import { AlertTriangle, RefreshCw, Scale } from 'lucide-react';
import { useConnection } from '../state/connection';
import { DisputeStatusBadge } from '../components/StageBadge';
import { BlastRadiusPanel } from '../components/ops/BlastRadiusPanel';
import {
  extractErrorMessage,
  formatCountdown,
  formatRelativeTime,
  formatTimestamp,
  shortId,
  useLiveNow,
} from '../components/ops/format';
import type { DisputeResponse, DisputeStatus } from '../api/types';
import '../components/ops/ops.css';

const DISPUTE_STATUSES: readonly { value: DisputeStatus | ''; label: string }[] = [
  { value: '', label: 'All' },
  { value: 'OPEN', label: 'Open' },
  { value: 'UPHELD_ROLLBACK', label: 'Upheld rollback' },
  { value: 'UPHELD_KILL', label: 'Upheld kill' },
  { value: 'DISMISSED', label: 'Dismissed' },
  { value: 'SUPERSEDED', label: 'Superseded' },
  { value: 'EXPIRED', label: 'Expired' },
];

export function DisputesView() {
  const {
    client,
    health,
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

  const [statusFilter, setStatusFilter] = useState<DisputeStatus | ''>('');
  const [directionFilter, setDirectionFilter] = useState<string>('');

  const [disputes, setDisputes] = useState<DisputeResponse[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  const [selectedDisputeId, setSelectedDisputeId] = useState<string | null>(null);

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

  useEffect(() => {
    void loadDisputes();
  }, [loadDisputes, clockVersion]);

  useEffect(() => {
    let refreshTimer: number | null = null;
    const unsubscribe = subscribeSse((evt) => {
      if (evt.type === 'domain') {
        if (refreshTimer !== null) window.clearTimeout(refreshTimer);
        refreshTimer = window.setTimeout(() => {
          refreshTimer = null;
          void loadDisputes();
        }, 250);
      }
    });
    return () => {
      unsubscribe();
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
    };
  }, [loadDisputes, subscribeSse]);

  const selectedDispute = useMemo(
    () => disputes.find((d) => d.dispute_id === selectedDisputeId) ?? null,
    [disputes, selectedDisputeId],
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

  const hasArbiterAccess = canAdjudicateDispute(directionFilter || undefined);

  return (
    <>
      <div className="view-header">
        <div>
          <h1 className="view-title">Dispute pool</h1>
          <p className="view-description">
            Inspect contested transactions, preview transitive taint blast radius on
            descendants, and adjudicate open disputes
          </p>
        </div>
        <div className="view-actions">
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void loadDisputes()}
            disabled={loading}
          >
            <RefreshCw size={16} strokeWidth={1.5} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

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
  );
}
