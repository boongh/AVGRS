import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  Archive,
  Check,
  GitBranch,
  Plus,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
  XCircle,
} from 'lucide-react';
import { ApiError } from '../api/client';
import type {
  DirectionResponse,
  DirectionStatus,
  NodeStage,
} from '../api/types';
import { DirectionStatusBadge } from '../components/StageBadge';
import { DirectionConfigPanel } from '../components/graph/DirectionConfigPanel';
import { DirectionModal } from '../components/graph/DirectionModal';
import { formatDuration, formatTimestamp } from '../components/graph/formatters';
import '../components/graph/graph.css';
import { useConnection } from '../state/connection';

type StatusFilter = 'ALL' | DirectionStatus;
type InspectorTab = 'contract' | 'execution' | 'metrics' | 'config';
type PendingLifecycleAction = 'approve' | 'deny' | 'archive' | null;

interface StageSummary {
  total: number;
  counts: Record<NodeStage, number>;
  tainted: number;
  disputed: number;
}

const EMPTY_STAGE_COUNTS: Record<NodeStage, number> = {
  PROPOSAL: 0,
  VERIFIED: 0,
  EVIDENCED: 0,
  ACCEPTED: 0,
  REJECTED: 0,
  EXPIRED: 0,
};

const STAGE_DOT_COLORS: Record<NodeStage, string> = {
  PROPOSAL: 'var(--stage-proposal-fg)',
  VERIFIED: 'var(--stage-verified-fg)',
  EVIDENCED: 'var(--stage-evidenced-fg)',
  ACCEPTED: 'var(--stage-accepted-fg)',
  REJECTED: 'var(--stage-rejected-fg)',
  EXPIRED: 'var(--stage-expired-fg)',
};

const STAGE_LABELS: Record<NodeStage, string> = {
  PROPOSAL: 'Proposal',
  VERIFIED: 'Verified',
  EVIDENCED: 'Evidenced',
  ACCEPTED: 'Accepted',
  REJECTED: 'Rejected',
  EXPIRED: 'Expired',
};

export function DirectionsView() {
  const {
    client,
    directions,
    refreshDirections,
    selectedDirectionId,
    selectDirection,
    canAdminDirection,
    isSystemAdmin,
    subscribeSse,
    clockVersion,
  } = useConnection();

  const [statusFilter, setStatusFilter] = useState<StatusFilter>('ALL');
  const [runnerFilter, setRunnerFilter] = useState<string>('');
  const [activeDirectionId, setActiveDirectionId] = useState<string | null>(
    selectedDirectionId,
  );
  const [activeTab, setActiveTab] = useState<InspectorTab>('contract');
  const [createOpen, setCreateOpen] = useState(false);

  const [stageSummaries, setStageSummaries] = useState<Record<string, StageSummary>>({});
  const [loadingRefresh, setLoadingRefresh] = useState(false);

  // Lifecycle action state
  const [pendingAction, setPendingAction] = useState<PendingLifecycleAction>(null);
  const [actionReason, setActionReason] = useState('');
  const [actionSubmitting, setActionSubmitting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const loadSummaries = useCallback(
    async (dirs: DirectionResponse[]) => {
      if (dirs.length === 0) {
        setStageSummaries({});
        return;
      }
      const entries = await Promise.all(
        dirs.map(async (d): Promise<[string, StageSummary] | null> => {
          try {
            const g = await client.getDirectionGraph(d.direction_id, {
              include_informational: false,
            });
            const counts: Record<NodeStage, number> = { ...EMPTY_STAGE_COUNTS };
            let tainted = 0;
            let disputed = 0;
            for (const n of g.nodes) {
              counts[n.effective_stage] = (counts[n.effective_stage] ?? 0) + 1;
              if (n.tainted) tainted += 1;
              if (n.disputes.open_count > 0) disputed += 1;
            }
            return [
              d.direction_id,
              { total: g.nodes.length, counts, tainted, disputed },
            ];
          } catch {
            return null;
          }
        }),
      );
      const next: Record<string, StageSummary> = {};
      for (const item of entries) {
        if (item) {
          next[item[0]] = item[1];
        }
      }
      setStageSummaries(next);
    },
    [client],
  );

  const handleRefresh = useCallback(async () => {
    setLoadingRefresh(true);
    try {
      const updated = await refreshDirections();
      await loadSummaries(updated);
    } finally {
      setLoadingRefresh(false);
    }
  }, [loadSummaries, refreshDirections]);

  useEffect(() => {
    void loadSummaries(directions);
  }, [directions, clockVersion, loadSummaries]);

  // Refresh stage counts on live SSE domain events
  useEffect(() => {
    let timer: number | null = null;
    const unsub = subscribeSse((evt) => {
      if (evt.type !== 'domain') return;
      if (timer !== null) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        void loadSummaries(directions);
      }, 350);
    });
    return () => {
      unsub();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [directions, loadSummaries, subscribeSse]);

  const runnerOptions = useMemo(() => {
    const set = new Set<string>();
    for (const d of directions) {
      set.add(d.execution_profile.runner_type);
    }
    return Array.from(set).sort();
  }, [directions]);

  const filteredDirections = useMemo(() => {
    return directions.filter((d) => {
      if (statusFilter !== 'ALL' && d.status !== statusFilter) return false;
      if (runnerFilter && d.execution_profile.runner_type !== runnerFilter) return false;
      return true;
    });
  }, [directions, runnerFilter, statusFilter]);

  useEffect(() => {
    if (
      activeDirectionId &&
      filteredDirections.some((d) => d.direction_id === activeDirectionId)
    ) {
      return;
    }
    if (
      selectedDirectionId &&
      filteredDirections.some((d) => d.direction_id === selectedDirectionId)
    ) {
      setActiveDirectionId(selectedDirectionId);
      return;
    }
    setActiveDirectionId(filteredDirections[0]?.direction_id ?? null);
  }, [activeDirectionId, filteredDirections, selectedDirectionId]);

  const selectedDirection = useMemo(
    () =>
      filteredDirections.find((d) => d.direction_id === activeDirectionId) ??
      directions.find((d) => d.direction_id === activeDirectionId) ??
      null,
    [activeDirectionId, directions, filteredDirections],
  );

  const canManageSelected = selectedDirection
    ? canAdminDirection(selectedDirection.direction_id)
    : false;

  // Reset tab if config tab is no longer accessible
  useEffect(() => {
    if (activeTab === 'config' && !canManageSelected) {
      setActiveTab('contract');
    }
  }, [activeTab, canManageSelected]);

  useEffect(() => {
    setPendingAction(null);
    setActionReason('');
    setActionError(null);
  }, [selectedDirection?.direction_id]);

  const statusCounts = useMemo(() => {
    const c: Record<DirectionStatus, number> = {
      ACTIVE: 0,
      PENDING_APPROVAL: 0,
      ARCHIVED: 0,
      DENIED: 0,
    };
    for (const d of directions) {
      c[d.status] = (c[d.status] ?? 0) + 1;
    }
    return c;
  }, [directions]);

  const executeLifecycleAction = async () => {
    if (!selectedDirection || !pendingAction) return;
    setActionSubmitting(true);
    setActionError(null);
    const payload = actionReason.trim() ? { reason: actionReason.trim() } : {};
    try {
      if (pendingAction === 'approve') {
        await client.approveDirection(selectedDirection.direction_id, payload);
      } else if (pendingAction === 'deny') {
        await client.denyDirection(selectedDirection.direction_id, payload);
      } else {
        await client.archiveDirection(selectedDirection.direction_id, payload);
      }
      setPendingAction(null);
      setActionReason('');
      await refreshDirections();
    } catch (err) {
      if (err instanceof ApiError) {
        setActionError(`${err.code}: ${err.message}`);
      } else if (err instanceof Error) {
        setActionError(err.message);
      } else {
        setActionError('Lifecycle update failed');
      }
    } finally {
      setActionSubmitting(false);
    }
  };

  const selectedSummary = selectedDirection
    ? stageSummaries[selectedDirection.direction_id]
    : undefined;

  const roleSeparationMode = selectedDirection?.role_separation_mode ?? 'NONE';
  const proposerCanEvidence = selectedDirection?.proposer_can_evidence ?? true;
  const requiredAcceptanceCount = selectedDirection?.required_acceptance_count ?? 1;
  const creditSettlementMode =
    selectedDirection?.credit_settlement_mode ?? 'ON_TERMINAL';
  const blindReviewLeases = selectedDirection?.blind_review_leases ?? false;
  const rejectedUnsealDelaySec = selectedDirection?.rejected_unseal_delay_sec ?? 0;
  const blindRedactedPointers = selectedDirection?.blind_redacted_pointers ?? [];

  const handleSelectSuperseded = (supersededId: string) => {
    const target = directions.find((d) => d.direction_id === supersededId);
    if (target) {
      if (statusFilter !== 'ALL' && target.status !== statusFilter) {
        setStatusFilter('ALL');
      }
      if (runnerFilter && target.execution_profile.runner_type !== runnerFilter) {
        setRunnerFilter('');
      }
    }
    setActiveDirectionId(supersededId);
    selectDirection(supersededId, false);
  };

  return (
    <div className="observatory-grid">
      <div className="view-header">
        <div>
          <h1 className="view-title">Research directions</h1>
          <p className="view-description">
            Inspect frozen verification contracts, monitor per-direction stage
            progress, and adjust prospective operational bounds.
          </p>
        </div>
        <div className="view-actions">
          <button
            type="button"
            className="btn"
            onClick={() => void handleRefresh()}
            disabled={loadingRefresh}
          >
            <RefreshCw size={15} strokeWidth={1.5} />
            <span>{loadingRefresh ? 'Refreshing' : 'Refresh'}</span>
          </button>
          {isSystemAdmin ? (
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => setCreateOpen(true)}
            >
              <Plus size={16} strokeWidth={1.5} />
              <span>New direction</span>
            </button>
          ) : null}
        </div>
      </div>

      <div className="stat-row">
        <div className="stat-tile">
          <span className="stat-label">Active directions</span>
          <span className="stat-value">{statusCounts.ACTIVE}</span>
          <span className="stat-meta">Accepting proposals and leases</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Pending approval</span>
          <span className="stat-value">{statusCounts.PENDING_APPROVAL}</span>
          <span className="stat-meta">Awaiting governance review</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Archived</span>
          <span className="stat-value">{statusCounts.ARCHIVED}</span>
          <span className="stat-meta">Read-only historical graphs</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Denied</span>
          <span className="stat-value">{statusCounts.DENIED}</span>
          <span className="stat-meta">Rejected before activation</span>
        </div>
      </div>

      <div className="toolbar">
        <div className="segmented" role="tablist" aria-label="Filter by status">
          {(
            [
              ['ALL', 'All'],
              ['ACTIVE', 'Active'],
              ['PENDING_APPROVAL', 'Pending'],
              ['ARCHIVED', 'Archived'],
              ['DENIED', 'Denied'],
            ] as const
          ).map(([value, label]) => (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={statusFilter === value}
              className={`segmented-btn ${statusFilter === value ? 'active' : ''}`}
              onClick={() => setStatusFilter(value)}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="toolbar-group">
          <label
            htmlFor="runner-type-filter"
            className="text-muted"
            style={{ fontSize: 12.5 }}
          >
            Runner
          </label>
          <select
            id="runner-type-filter"
            className="select select-sm mono"
            style={{ width: 'auto', minWidth: 220 }}
            value={runnerFilter}
            onChange={(e) => setRunnerFilter(e.target.value)}
          >
            <option value="">All runner types</option>
            {runnerOptions.map((rt) => (
              <option key={rt} value={rt}>
                {rt}
              </option>
            ))}
          </select>
        </div>
      </div>

      {filteredDirections.length === 0 ? (
        <div className="panel">
          <div className="empty-state">
            <h2 className="empty-state-title">No matching directions</h2>
            <p className="empty-state-body">
              {directions.length === 0
                ? 'This server has no registered research directions yet.'
                : 'Adjust the status or runner filter to view other directions.'}
            </p>
            {isSystemAdmin && directions.length === 0 ? (
              <button
                type="button"
                className="btn btn-primary"
                style={{ marginTop: 8 }}
                onClick={() => setCreateOpen(true)}
              >
                <Plus size={15} strokeWidth={1.5} />
                <span>Create first direction</span>
              </button>
            ) : null}
          </div>
        </div>
      ) : (
        <div className="directions-layout">
          {/* Left directory column */}
          <div className="panel">
            <div className="panel-header">
              <div>
                <h2 className="panel-title">Directions</h2>
                <p className="panel-subtitle tabular">
                  {filteredDirections.length} of {directions.length} shown
                </p>
              </div>
            </div>
            <div className="direction-list">
              {filteredDirections.map((dir) => {
                const isSelected = selectedDirection?.direction_id === dir.direction_id;
                const sum = stageSummaries[dir.direction_id];
                return (
                  <button
                    key={dir.direction_id}
                    type="button"
                    className={`direction-row ${isSelected ? 'selected' : ''}`}
                    onClick={() => {
                      setActiveDirectionId(dir.direction_id);
                      selectDirection(dir.direction_id, false);
                    }}
                  >
                    <div className="direction-row-head">
                      <div style={{ minWidth: 0 }}>
                        <h3 className="direction-row-title">{dir.title}</h3>
                        <div className="direction-row-id truncate">
                          {dir.direction_id}
                        </div>
                      </div>
                      <DirectionStatusBadge status={dir.status} />
                    </div>
                    <div
                      className="mono text-secondary truncate"
                      style={{ fontSize: 12 }}
                      title={dir.execution_profile.runner_type}
                    >
                      {dir.execution_profile.runner_type}
                    </div>
                    {sum ? (
                      <div className="stage-strip">
                        <span className="stage-count-chip">
                          {sum.total} {sum.total === 1 ? 'node' : 'nodes'}
                        </span>
                        {(['PROPOSAL', 'VERIFIED', 'EVIDENCED', 'ACCEPTED'] as NodeStage[]).map(
                          (st) =>
                            sum.counts[st] > 0 ? (
                              <span key={st} className="stage-count-chip">
                                <span
                                  className="stage-dot"
                                  style={{ background: STAGE_DOT_COLORS[st] }}
                                />
                                <span>
                                  {STAGE_LABELS[st].slice(0, 3)} {sum.counts[st]}
                                </span>
                              </span>
                            ) : null,
                        )}
                        {sum.tainted > 0 ? (
                          <span className="badge badge-tainted">
                            {sum.tainted} tainted
                          </span>
                        ) : null}
                      </div>
                    ) : (
                      <span className="text-muted" style={{ fontSize: 12 }}>
                        Loading stage summary
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Right detail & contract inspector */}
          {selectedDirection ? (
            <div className="panel">
              <div className="panel-header" style={{ flexWrap: 'wrap' }}>
                <div style={{ minWidth: 0 }}>
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 10,
                      flexWrap: 'wrap',
                    }}
                  >
                    <h2 className="panel-title">{selectedDirection.title}</h2>
                    <DirectionStatusBadge status={selectedDirection.status} />
                  </div>
                  <p className="panel-subtitle mono">
                    {selectedDirection.direction_id}
                  </p>
                </div>

                <div className="view-actions">
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => selectDirection(selectedDirection.direction_id, true)}
                  >
                    <GitBranch size={14} strokeWidth={1.5} />
                    <span>Open graph</span>
                  </button>

                  {canManageSelected && selectedDirection.status === 'PENDING_APPROVAL' ? (
                    <>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => setPendingAction('approve')}
                      >
                        <Check size={14} strokeWidth={1.5} />
                        <span>Approve</span>
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger btn-sm"
                        onClick={() => setPendingAction('deny')}
                      >
                        <XCircle size={14} strokeWidth={1.5} />
                        <span>Deny</span>
                      </button>
                    </>
                  ) : null}

                  {canManageSelected && selectedDirection.status === 'ACTIVE' ? (
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => setPendingAction('archive')}
                    >
                      <Archive size={14} strokeWidth={1.5} />
                      <span>Archive</span>
                    </button>
                  ) : null}
                </div>
              </div>

              {/* Inline lifecycle confirmation box */}
              {canManageSelected && pendingAction ? (
                <div className="panel-body-compact" style={{ borderBottom: '1px solid var(--border-subtle)' }}>
                  <div className="lifecycle-bar">
                    <div style={{ fontSize: 13.5, fontWeight: 500 }}>
                      {pendingAction === 'approve'
                        ? 'Approve direction and activate proposal intake'
                        : pendingAction === 'deny'
                          ? 'Deny direction proposal'
                          : 'Archive direction (halts new proposals and leases)'}
                    </div>
                    <label className="field">
                      <span className="field-label">Audit reason (recorded in direction_events)</span>
                      <input
                        className="input"
                        type="text"
                        placeholder="Optional rationale for the governance audit log"
                        value={actionReason}
                        onChange={(e) => setActionReason(e.target.value)}
                      />
                    </label>
                    {actionError ? (
                      <div className="banner banner-error">
                        <AlertCircle size={15} strokeWidth={1.5} />
                        <span>{actionError}</span>
                      </div>
                    ) : null}
                    <div style={{ display: 'flex', gap: 8 }}>
                      <button
                        type="button"
                        className={
                          pendingAction === 'approve'
                            ? 'btn btn-primary btn-sm'
                            : 'btn btn-danger btn-sm'
                        }
                        disabled={actionSubmitting}
                        onClick={() => void executeLifecycleAction()}
                      >
                        {actionSubmitting
                          ? 'Submitting'
                          : pendingAction === 'approve'
                            ? 'Confirm approve'
                            : pendingAction === 'deny'
                              ? 'Confirm deny'
                              : 'Confirm archive'}
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={actionSubmitting}
                        onClick={() => {
                          setPendingAction(null);
                          setActionError(null);
                        }}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                </div>
              ) : null}

              {/* Overview metadata strip */}
              <div
                className="panel-body-compact"
                style={{ borderBottom: '1px solid var(--border-subtle)' }}
              >
                {selectedDirection.description ? (
                  <p
                    className="text-secondary"
                    style={{ margin: '0 0 12px', fontSize: 13.5, maxWidth: '75ch' }}
                  >
                    {selectedDirection.description}
                  </p>
                ) : null}
                <div className="kv-grid">
                  <div className="kv-item">
                    <span className="kv-label">Runner type</span>
                    <span className="kv-value mono">
                      {selectedDirection.execution_profile.runner_type}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Created by</span>
                    <span className="kv-value mono">{selectedDirection.created_by}</span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Created at</span>
                    <span className="kv-value mono">
                      {formatTimestamp(selectedDirection.created_at)}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Stage TTLs (P / V / E)</span>
                    <span className="kv-value mono">
                      {formatDuration(selectedDirection.stage_ttls.proposal_sec)} /{' '}
                      {formatDuration(selectedDirection.stage_ttls.verified_sec)} /{' '}
                      {formatDuration(selectedDirection.stage_ttls.evidenced_sec)}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Quorum and leases</span>
                    <span className="kv-value mono">
                      {selectedDirection.required_evidence_count} evidencer(s),{' '}
                      {selectedDirection.max_concurrent_leases} concurrent
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Void limits</span>
                    <span className="kv-value mono">
                      depth {selectedDirection.max_void_depth}, total{' '}
                      {selectedDirection.max_voids_per_node}
                    </span>
                  </div>
                </div>

                {/* Hardening and governance policy */}
                <div
                  style={{
                    marginTop: 12,
                    paddingTop: 12,
                    borderTop: '1px solid var(--border-subtle)',
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 6,
                      marginBottom: 10,
                    }}
                  >
                    <ShieldCheck size={14} strokeWidth={1.5} className="text-muted" />
                    <span style={{ fontSize: 12.5, fontWeight: 600 }}>
                      Hardening and governance policy
                    </span>
                  </div>
                  <div className="kv-grid">
                    <div className="kv-item">
                      <span className="kv-label">Role separation mode</span>
                      <span className="kv-value">
                        <span
                          className={`badge mono ${
                            roleSeparationMode === 'STRICT_NODE'
                              ? 'badge-accent'
                              : roleSeparationMode === 'DOER_CHECKER'
                                ? 'badge-stage-VERIFIED'
                                : ''
                          }`}
                        >
                          {roleSeparationMode}
                        </span>
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Proposer can evidence</span>
                      <span className="kv-value">
                        <span
                          className={`badge ${
                            proposerCanEvidence ? '' : 'badge-tainted'
                          }`}
                        >
                          {proposerCanEvidence ? 'Allowed' : 'Disallowed'}
                        </span>
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Acceptance quorum</span>
                      <span className="kv-value">
                        <span
                          className={`badge mono ${
                            requiredAcceptanceCount === 2 ? 'badge-accent' : ''
                          }`}
                        >
                          k = {requiredAcceptanceCount}
                        </span>
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Credit settlement mode</span>
                      <span className="kv-value">
                        <span
                          className={`badge mono ${
                            creditSettlementMode === 'TIMER_WITH_CLAWBACK'
                              ? 'badge-tainted'
                              : ''
                          }`}
                        >
                          {creditSettlementMode}
                        </span>
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Blind review leases</span>
                      <span className="kv-value">
                        <span
                          className={`badge ${blindReviewLeases ? 'badge-accent' : ''}`}
                        >
                          {blindReviewLeases ? 'Enabled' : 'Disabled'}
                        </span>
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Rejected unseal delay</span>
                      <span className="kv-value mono">
                        {rejectedUnsealDelaySec > 0
                          ? formatDuration(rejectedUnsealDelaySec)
                          : 'Immediate (0s)'}
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Self-attestation</span>
                      <span className="kv-value">
                        <span
                          className={`badge ${
                            selectedDirection.allow_self_attestation ? 'badge-warn' : ''
                          }`}
                        >
                          {selectedDirection.allow_self_attestation
                            ? 'Allowed'
                            : 'Forbidden'}
                        </span>
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Blind redacted pointers</span>
                      <span className="kv-value">
                        {blindRedactedPointers.length > 0 ? (
                          <span style={{ display: 'inline-flex', flexWrap: 'wrap', gap: 4 }}>
                            {blindRedactedPointers.map((ptr, idx) => (
                              <span key={`${ptr}-${idx}`} className="badge mono">
                                {ptr || '""'}
                              </span>
                            ))}
                          </span>
                        ) : (
                          <span className="text-muted">None</span>
                        )}
                      </span>
                    </div>
                    {selectedDirection.supersedes_direction_id ? (
                      <div className="kv-item">
                        <span className="kv-label">Supersedes direction</span>
                        <span className="kv-value">
                          <button
                            type="button"
                            className="link-btn"
                            title={`Inspect superseded direction ${selectedDirection.supersedes_direction_id}`}
                            onClick={() =>
                              handleSelectSuperseded(
                                selectedDirection.supersedes_direction_id!,
                              )
                            }
                          >
                            {selectedDirection.supersedes_direction_id}
                          </button>
                        </span>
                      </div>
                    ) : null}
                  </div>
                </div>

                {selectedSummary ? (
                  <div
                    className="stage-strip"
                    style={{
                      marginTop: 12,
                      paddingTop: 12,
                      borderTop: '1px solid var(--border-subtle)',
                    }}
                  >
                    {(['PROPOSAL', 'VERIFIED', 'EVIDENCED', 'ACCEPTED', 'REJECTED', 'EXPIRED'] as NodeStage[]).map(
                      (st) => (
                        <span key={st} className={`badge badge-stage-${st} tabular`}>
                          {STAGE_LABELS[st]}: {selectedSummary.counts[st]}
                        </span>
                      ),
                    )}
                    {selectedSummary.tainted > 0 ? (
                      <span className="badge badge-tainted tabular">
                        Tainted: {selectedSummary.tainted}
                      </span>
                    ) : null}
                    {selectedSummary.disputed > 0 ? (
                      <span className="badge badge-warn tabular">
                        Open disputes: {selectedSummary.disputed}
                      </span>
                    ) : null}
                  </div>
                ) : null}
              </div>

              {/* Inspector Tabs */}
              <div className="tab-bar" role="tablist">
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'contract'}
                  className={`tab-btn ${activeTab === 'contract' ? 'active' : ''}`}
                  onClick={() => setActiveTab('contract')}
                >
                  Hypothesis and rubric
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'execution'}
                  className={`tab-btn ${activeTab === 'execution' ? 'active' : ''}`}
                  onClick={() => setActiveTab('execution')}
                >
                  Execution profile
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'metrics'}
                  className={`tab-btn ${activeTab === 'metrics' ? 'active' : ''}`}
                  onClick={() => setActiveTab('metrics')}
                >
                  Indexed metrics ({Object.keys(selectedDirection.indexed_metrics).length})
                </button>
                {canManageSelected ? (
                  <button
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'config'}
                    className={`tab-btn ${activeTab === 'config' ? 'active' : ''}`}
                    onClick={() => setActiveTab('config')}
                    style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
                  >
                    <SlidersHorizontal size={14} strokeWidth={1.5} />
                    <span>Operational config</span>
                  </button>
                ) : null}
              </div>

              <div className="panel-body">
                {activeTab === 'contract' ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
                    <div>
                      <h3 className="config-section-title">Verification rubric</h3>
                      {typeof selectedDirection.verification_rubric === 'string' ? (
                        <div className="code-block" style={{ fontFamily: 'var(--font-sans)' }}>
                          {selectedDirection.verification_rubric}
                        </div>
                      ) : (
                        <pre className="code-block">
                          {JSON.stringify(selectedDirection.verification_rubric, null, 2)}
                        </pre>
                      )}
                    </div>

                    <div>
                      <h3 className="config-section-title">Hypothesis schema</h3>
                      <pre className="code-block">
                        {JSON.stringify(selectedDirection.hypothesis_schema, null, 2)}
                      </pre>
                    </div>

                    <div>
                      <h3 className="config-section-title">Acceptance criteria</h3>
                      <pre className="code-block">
                        {JSON.stringify(selectedDirection.acceptance_criteria, null, 2)}
                      </pre>
                    </div>
                  </div>
                ) : null}

                {activeTab === 'execution' ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
                    <div>
                      <h3 className="config-section-title">
                        Input slots ({selectedDirection.execution_profile.input_slots.length})
                      </h3>
                      {selectedDirection.execution_profile.input_slots.length === 0 ? (
                        <p className="text-muted" style={{ margin: 0, fontSize: 13 }}>
                          No input artifact slots declared.
                        </p>
                      ) : (
                        <div className="table-wrap">
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th>Slot</th>
                                <th>Media type</th>
                                <th>Required</th>
                                <th className="num">Max bytes</th>
                                <th>Description</th>
                              </tr>
                            </thead>
                            <tbody>
                              {selectedDirection.execution_profile.input_slots.map((slot) => (
                                <tr key={slot.name}>
                                  <td className="mono">{slot.name}</td>
                                  <td className="mono text-secondary">{slot.media_type}</td>
                                  <td>{slot.required ? 'Yes' : 'Optional'}</td>
                                  <td className="num">
                                    {slot.max_bytes.toLocaleString()}
                                  </td>
                                  <td className="text-secondary">
                                    {slot.description || '—'}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>

                    <div>
                      <h3 className="config-section-title">
                        Output slots ({selectedDirection.execution_profile.output_slots.length})
                      </h3>
                      {selectedDirection.execution_profile.output_slots.length === 0 ? (
                        <p className="text-muted" style={{ margin: 0, fontSize: 13 }}>
                          No output artifact slots declared.
                        </p>
                      ) : (
                        <div className="table-wrap">
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th>Slot</th>
                                <th>Media type</th>
                                <th>Required</th>
                                <th className="num">Max bytes</th>
                                <th>Description</th>
                              </tr>
                            </thead>
                            <tbody>
                              {selectedDirection.execution_profile.output_slots.map((slot) => (
                                <tr key={slot.name}>
                                  <td className="mono">{slot.name}</td>
                                  <td className="mono text-secondary">{slot.media_type}</td>
                                  <td>{slot.required ? 'Yes' : 'Optional'}</td>
                                  <td className="num">
                                    {slot.max_bytes.toLocaleString()}
                                  </td>
                                  <td className="text-secondary">
                                    {slot.description || '—'}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>

                    <div>
                      <h3 className="config-section-title">Evidence schema</h3>
                      <pre className="code-block">
                        {JSON.stringify(
                          selectedDirection.execution_profile.evidence_schema,
                          null,
                          2,
                        )}
                      </pre>
                    </div>
                  </div>
                ) : null}

                {activeTab === 'metrics' ? (
                  <div>
                    <h3 className="config-section-title">Declared indexed metrics</h3>
                    {Object.keys(selectedDirection.indexed_metrics).length === 0 ? (
                      <p className="text-muted" style={{ margin: 0, fontSize: 13 }}>
                        No indexed metrics configured for frontier sorting.
                      </p>
                    ) : (
                      <div className="table-wrap">
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Metric name</th>
                              <th>JSON pointer</th>
                              <th>Order</th>
                              <th>Aggregation</th>
                            </tr>
                          </thead>
                          <tbody>
                            {Object.entries(selectedDirection.indexed_metrics).map(
                              ([name, spec]) => (
                                <tr key={name}>
                                  <td className="mono">{name}</td>
                                  <td className="mono text-secondary">{spec.pointer}</td>
                                  <td className="mono">{spec.order}</td>
                                  <td className="mono">
                                    {spec.aggregation ?? 'median'}
                                  </td>
                                </tr>
                              ),
                            )}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </div>
                ) : null}

                {activeTab === 'config' && canManageSelected ? (
                  <DirectionConfigPanel
                    direction={selectedDirection}
                    onUpdated={() => {
                      void refreshDirections();
                    }}
                  />
                ) : null}
              </div>
            </div>
          ) : null}
        </div>
      )}

      <DirectionModal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={(created) => {
          void refreshDirections().then(() => {
            setActiveDirectionId(created.direction_id);
            selectDirection(created.direction_id, false);
          });
        }}
      />
    </div>
  );
}
