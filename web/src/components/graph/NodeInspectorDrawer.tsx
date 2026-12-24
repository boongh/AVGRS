import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Copy,
  ExternalLink,
  Gavel,
  Link2,
  ShieldAlert,
  X,
} from 'lucide-react';
import { ApiError } from '../../api/client';
import type {
  DirectionResponse,
  EvidenceAttestation,
  NodeDetailResponse,
  NodeEvent,
} from '../../api/types';
import { useConnection } from '../../state/connection';
import { StageBadge } from '../StageBadge';
import { ArtifactPreview } from './ArtifactPreview';
import {
  extractNodeTitle,
  formatCountdown,
  formatMetricValue,
  formatTimestamp,
  shortHash,
  shortId,
  useLiveNow,
} from './formatters';

export interface NodeInspectorDrawerProps {
  nodeId: string | null;
  direction: DirectionResponse | null;
  onClose: () => void;
  onNavigateNode: (nodeId: string) => void;
  onDisputeOpened?: () => void;
}

const DISPUTE_REASON_SUGGESTIONS = [
  'FABRICATED_EVIDENCE',
  'METHODOLOGY_FLAW',
  'RUBRIC_VIOLATION',
  'DATA_LEAKAGE',
  'REPRODUCIBILITY_FAILURE',
];

function describeEvent(ev: NodeEvent): string {
  if (ev.kind === 'NODE_CREATED') {
    return `Created (${ev.lineage_kind}, ${ev.parents.length} parent${ev.parents.length === 1 ? '' : 's'})`;
  }
  if (ev.kind === 'STAGE_ADVANCED') {
    return `${ev.from_stage} to ${ev.to_stage} via ${ev.gate}`;
  }
  if (ev.kind === 'NODE_REJECTED') {
    return `Rejected from ${ev.from_stage} via ${ev.gate} (${ev.reason_code})`;
  }
  if (ev.kind === 'PARENT_REPINNED') {
    return `Re-pinned ${shortId(ev.parent_node_id, 14)} from ${shortId(ev.old_parent_tx_id, 14)} to ${shortId(ev.new_parent_tx_id, 14)}`;
  }
  return `Voided ${shortId(ev.target_tx_id, 14)} (${ev.reason_code})`;
}

export function NodeInspectorDrawer({
  nodeId,
  direction,
  onClose,
  onNavigateNode,
  onDisputeOpened,
}: NodeInspectorDrawerProps) {
  const {
    client,
    health,
    isAuthenticated,
    testClockNow,
    clockVersion,
    effectiveNow,
    subscribeSse,
  } = useConnection();

  const [detail, setDetail] = useState<NodeDetailResponse | null>(null);
  const [events, setEvents] = useState<NodeEvent[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showFullLog, setShowFullLog] = useState(false);
  const [copiedId, setCopiedId] = useState(false);

  // Open Dispute form state
  const [targetTxId, setTargetTxId] = useState('');
  const [reasonCode, setReasonCode] = useState('METHODOLOGY_FLAW');
  const [rationale, setRationale] = useState('');
  const [disputeSubmitting, setDisputeSubmitting] = useState(false);
  const [disputeError, setDisputeError] = useState<string | null>(null);
  const [disputeSuccess, setDisputeSuccess] = useState<string | null>(null);

  const nowEpoch = useLiveNow(
    effectiveNow,
    health?.test_clock_enabled === true,
    testClockNow,
  );

  const loadNode = useCallback(
    async (targetId: string, silent = false) => {
      if (!silent) {
        setLoading(true);
        setError(null);
      }
      try {
        const [nodeRes, eventsRes] = await Promise.all([
          client.getNode(targetId),
          client.getNodeEvents(targetId),
        ]);
        setDetail(nodeRes);
        setEvents(eventsRes.events);
      } catch (err) {
        if (err instanceof ApiError) {
          setError(`${err.code}: ${err.message}`);
        } else if (err instanceof Error) {
          setError(err.message);
        } else {
          setError('Failed to load node details');
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [client],
  );

  useEffect(() => {
    if (!nodeId) {
      setDetail(null);
      setEvents([]);
      return;
    }
    setDisputeError(null);
    setDisputeSuccess(null);
    setRationale('');
    setShowFullLog(false);
    void loadNode(nodeId);
  }, [nodeId, clockVersion, loadNode]);

  // Keep inspector live on SSE domain updates for this node or its direction
  useEffect(() => {
    if (!nodeId) return;
    let timer: number | null = null;
    const unsub = subscribeSse((evt) => {
      if (evt.type !== 'domain') return;
      if (
        evt.data.node_id === nodeId ||
        (detail && evt.data.direction_id === detail.direction_id)
      ) {
        if (timer !== null) window.clearTimeout(timer);
        timer = window.setTimeout(() => {
          void loadNode(nodeId, true);
        }, 250);
      }
    });
    return () => {
      unsub();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [detail, loadNode, nodeId, subscribeSse]);

  // Escape key closes drawer
  useEffect(() => {
    if (!nodeId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [nodeId, onClose]);

  const eligibleDisputeTargets = useMemo(() => {
    if (!detail) return [];
    return detail.active_chain.filter((ev) => ev.kind !== 'NODE_CREATED');
  }, [detail]);

  useEffect(() => {
    const latestTarget = eligibleDisputeTargets[eligibleDisputeTargets.length - 1];
    if (!latestTarget) {
      setTargetTxId('');
      return;
    }
    setTargetTxId((prev) =>
      eligibleDisputeTargets.some((ev) => ev.tx_id === prev)
        ? prev
        : latestTarget.tx_id,
    );
  }, [eligibleDisputeTargets]);

  // Group evidence attestations by attempt_epoch
  const attestationsByEpoch = useMemo(() => {
    if (!detail) return [];
    const groups = new Map<number, EvidenceAttestation[]>();
    for (const att of detail.evidence_attestations) {
      const epoch = att.attempt_epoch ?? 1;
      const list = groups.get(epoch);
      if (list) list.push(att);
      else groups.set(epoch, [att]);
    }
    return Array.from(groups.entries()).sort((a, b) => b[0] - a[0]);
  }, [detail]);

  if (!nodeId) return null;

  const requiredEvidence = direction?.required_evidence_count ?? 1;
  const maxVoidDepth = direction?.max_void_depth ?? 3;
  const maxVoidsPerNode = direction?.max_voids_per_node ?? 10;

  const deadlineInfo = formatCountdown(detail?.stage_deadline, nowEpoch, 'Expired');
  const cooldownInfo = formatCountdown(detail?.cooldown_until, nowEpoch, 'Cleared');

  const nodeTitle = detail ? extractNodeTitle(detail.payload) : null;

  const handleOpenDispute = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!detail || !targetTxId || !reasonCode.trim() || !rationale.trim()) return;
    setDisputeSubmitting(true);
    setDisputeError(null);
    setDisputeSuccess(null);
    try {
      const created = await client.openDispute(detail.node_id, {
        target_tx_id: targetTxId,
        reason_code: reasonCode.trim(),
        rationale: rationale.trim(),
      });
      setDisputeSuccess(`Opened dispute ${created.dispute_id} targeting ${shortId(targetTxId, 14)}`);
      setRationale('');
      await loadNode(detail.node_id, true);
      onDisputeOpened?.();
    } catch (err) {
      if (err instanceof ApiError) {
        setDisputeError(`${err.code}: ${err.message}`);
      } else if (err instanceof Error) {
        setDisputeError(err.message);
      } else {
        setDisputeError('Failed to open dispute');
      }
    } finally {
      setDisputeSubmitting(false);
    }
  };

  return (
    <div
      className="drawer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={`Node inspector for ${nodeId}`}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="drawer-panel">
        <div className="drawer-header">
          <div style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span className="mono" style={{ fontSize: 14, fontWeight: 600 }}>
                {shortId(nodeId, 28)}
              </span>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                onClick={() => {
                  void navigator.clipboard?.writeText(nodeId).then(() => {
                    setCopiedId(true);
                    window.setTimeout(() => setCopiedId(false), 1400);
                  });
                }}
                title="Copy full node ID"
              >
                <Copy size={12} strokeWidth={1.5} />
                <span>{copiedId ? 'Copied' : 'Copy'}</span>
              </button>
            </div>
            {nodeTitle ? (
              <div style={{ fontSize: 13.5, color: 'var(--text-secondary)', marginTop: 4 }}>
                {nodeTitle}
              </div>
            ) : null}
            {detail ? (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 8, flexWrap: 'wrap' }}>
                <StageBadge stage={detail.effective_stage} tainted={detail.tainted} />
                <span className="badge mono">{detail.lineage_kind}</span>
                {detail.disputes.open_count > 0 ? (
                  <span className="badge badge-danger tabular">
                    {detail.disputes.open_count} open{' '}
                    {detail.disputes.open_count === 1 ? 'dispute' : 'disputes'}
                  </span>
                ) : null}
              </div>
            ) : null}
          </div>

          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={onClose}
            aria-label="Close node inspector"
          >
            <X size={16} strokeWidth={1.5} />
          </button>
        </div>

        <div className="drawer-body">
          {loading ? (
            <div className="empty-state">
              <p className="empty-state-body">Loading node state and event chain</p>
            </div>
          ) : error ? (
            <div className="banner banner-error">
              <AlertCircle size={16} strokeWidth={1.5} />
              <span>{error}</span>
            </div>
          ) : detail ? (
            <>
              {/* Taint Quarantine Report */}
              {detail.tainted || detail.taint_report.broken_pins.length > 0 ? (
                <div className="banner banner-warn">
                  <ShieldAlert size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <div style={{ fontWeight: 600 }}>
                      Quarantined by broken ancestor pin
                    </div>
                    <div style={{ fontSize: 12.5 }}>
                      This node cannot serve as a structural parent until every broken
                      ancestor pin is restored by redo.
                    </div>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                      {detail.taint_report.broken_pins.map((pin, idx) => (
                        <div
                          key={`${pin.node_id}-${pin.parent_node_id}-${idx}`}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 6,
                            flexWrap: 'wrap',
                            fontSize: 12,
                          }}
                        >
                          <span className="mono">{shortId(pin.node_id, 14)}</span>
                          <span>pins</span>
                          <button
                            type="button"
                            className="link-btn"
                            onClick={() => onNavigateNode(pin.parent_node_id)}
                          >
                            {pin.parent_node_id}
                          </button>
                          <span className="mono text-muted">
                            @ {shortId(pin.parent_tx_id, 14)}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>
              ) : null}

              {/* Telemetry & Live Countdowns */}
              <div className="drawer-section">
                <h3 className="drawer-section-title">State and timers</h3>
                <div className="kv-grid">
                  <div className="kv-item">
                    <span className="kv-label">Base / effective stage</span>
                    <span className="kv-value mono">
                      {detail.base_stage} / {detail.effective_stage}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Head tx_id</span>
                    <span className="kv-value mono" title={detail.head_tx_id}>
                      {shortId(detail.head_tx_id, 18)}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Void depth / max</span>
                    <span className="kv-value mono tabular">
                      {detail.redo_stack.void_depth} / {maxVoidDepth}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Total voids / max</span>
                    <span className="kv-value mono tabular">
                      {detail.redo_stack.total_voids} / {maxVoidsPerNode}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Active leases</span>
                    <span className="kv-value mono tabular">
                      {detail.active_lease_count} / {detail.max_concurrent_leases}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span className="kv-label">Created by</span>
                    <span className="kv-value mono">{detail.created_by}</span>
                  </div>
                  <div className="kv-item">
                    <span
                      className="kv-label"
                      style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
                    >
                      <Clock size={12} strokeWidth={1.5} />
                      <span>Stage deadline</span>
                    </span>
                    <span
                      className="kv-value mono tabular"
                      style={
                        deadlineInfo.expired ? { color: 'var(--danger-fg)' } : undefined
                      }
                      title={formatTimestamp(detail.stage_deadline)}
                    >
                      {detail.stage_deadline !== null ? deadlineInfo.label : 'None (terminal)'}
                    </span>
                  </div>
                  <div className="kv-item">
                    <span
                      className="kv-label"
                      style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
                    >
                      <Clock size={12} strokeWidth={1.5} />
                      <span>Appeal cooldown</span>
                    </span>
                    <span
                      className="kv-value mono tabular"
                      style={
                        detail.cooldown_until !== null && !cooldownInfo.expired
                          ? { color: 'var(--taint-fg)' }
                          : undefined
                      }
                      title={formatTimestamp(detail.cooldown_until)}
                    >
                      {detail.cooldown_until !== null ? cooldownInfo.label : 'None'}
                    </span>
                  </div>
                </div>

                {Object.keys(detail.metrics).length > 0 ? (
                  <div
                    style={{
                      marginTop: 8,
                      display: 'flex',
                      flexWrap: 'wrap',
                      gap: 8,
                    }}
                  >
                    {Object.entries(detail.metrics).map(([k, v]) => (
                      <span key={k} className="badge badge-accent mono tabular">
                        {k}: {formatMetricValue(v)}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>

              {/* Multi-evidencer Quorum Progress */}
              <div className="drawer-section">
                <div className="drawer-section-head">
                  <h3 className="drawer-section-title">Evidence quorum progress</h3>
                  <span className="mono text-muted" style={{ fontSize: 12 }}>
                    Required: {requiredEvidence}
                  </span>
                </div>

                {attestationsByEpoch.length === 0 ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ transform: 'scaleX(0)' }} />
                    </div>
                    <span className="text-muted" style={{ fontSize: 12.5 }}>
                      0 / {requiredEvidence} evidence attestations submitted
                    </span>
                  </div>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                    {attestationsByEpoch.map(([epoch, list], groupIdx) => {
                      const ratio = Math.min(1, list.length / Math.max(1, requiredEvidence));
                      const complete = list.length >= requiredEvidence;
                      return (
                        <div
                          key={epoch}
                          style={{
                            padding: 12,
                            border: '1px solid var(--border-subtle)',
                            borderRadius: 'var(--radius-sm)',
                            background: 'var(--bg-elevated)',
                            display: 'flex',
                            flexDirection: 'column',
                            gap: 8,
                          }}
                        >
                          <div className="chain-item-head">
                            <span className="mono" style={{ fontSize: 12.5, fontWeight: 500 }}>
                              Attempt epoch {epoch}
                              {groupIdx === 0 ? ' (latest)' : ''}
                            </span>
                            <span
                              className={`badge tabular ${complete ? 'badge-ok' : 'badge-accent'}`}
                            >
                              {list.length} / {requiredEvidence}
                            </span>
                          </div>
                          <div className="progress-track">
                            <div
                              className={`progress-fill ${complete ? 'complete' : ''}`}
                              style={{ transform: `scaleX(${ratio})` }}
                            />
                          </div>
                          {list.map((att, index) => (
                            <details
                              key={att.attestation_id ?? index}
                              style={{
                                borderTop: '1px solid var(--border-subtle)',
                                paddingTop: 8,
                              }}
                            >
                              <summary
                                className="mono"
                                style={{
                                  fontSize: 12,
                                  cursor: 'pointer',
                                  color: 'var(--text-secondary)',
                                }}
                              >
                                {att.actor_id ?? 'Hidden'} ({formatTimestamp(att.submitted_at)})
                              </summary>
                              <pre
                                className="code-block"
                                style={{ marginTop: 8, fontSize: 11.5 }}
                              >
                                {JSON.stringify(att.evidence_payload, null, 2)}
                              </pre>
                            </details>
                          ))}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Active Chain vs Redo Stack */}
              <div className="drawer-section">
                <div className="drawer-section-head">
                  <h3 className="drawer-section-title">
                    Active chain ({detail.active_chain.length}) and redo stack (
                    {detail.redo_stack.depth})
                  </h3>
                  <button
                    type="button"
                    className="btn btn-xs"
                    onClick={() => setShowFullLog((v) => !v)}
                  >
                    {showFullLog
                      ? 'Show active chain'
                      : `Full append-only log (${events.length})`}
                  </button>
                </div>

                {!showFullLog ? (
                  <>
                    <div className="chain-list">
                      {detail.active_chain.map((ev) => {
                        const isContested = detail.disputes.contested_tx_ids.includes(ev.tx_id);
                        return (
                          <div
                            key={ev.tx_id}
                            className={`chain-item ${ev.kind === 'NODE_REJECTED' ? 'rejected' : ''}`}
                          >
                            <div className="chain-item-head">
                              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                <span className="badge mono">#{ev.seq}</span>
                                <span className="mono" style={{ fontSize: 12, fontWeight: 500 }}>
                                  {ev.kind}
                                </span>
                                {isContested ? (
                                  <span className="badge badge-danger">Contested</span>
                                ) : null}
                              </div>
                              <span className="mono text-muted" style={{ fontSize: 11.5 }}>
                                {shortId(ev.tx_id, 14)}
                              </span>
                            </div>
                            <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                              {describeEvent(ev)}
                            </div>
                            <div className="mono text-muted" style={{ fontSize: 11.5 }}>
                              {ev.actor_id ?? 'Hidden'} | {formatTimestamp(ev.timestamp)}
                            </div>
                          </div>
                        );
                      })}
                    </div>

                    {detail.redo_stack.depth > 0 ? (
                      <div className="chain-item voided">
                        <div className="chain-item-head">
                          <span style={{ fontSize: 12.5, fontWeight: 600, color: 'var(--taint-fg)' }}>
                            Suspended redo stack ({detail.redo_stack.depth}{' '}
                            {detail.redo_stack.depth === 1 ? 'tx' : 'txs'})
                          </span>
                          {detail.redo_stack.last_void_tx_id ? (
                            <span className="mono" style={{ fontSize: 11.5 }}>
                              last void: {shortId(detail.redo_stack.last_void_tx_id, 14)}
                            </span>
                          ) : null}
                        </div>
                        <div className="mono" style={{ fontSize: 11.5 }}>
                          Voided tx_ids: {detail.redo_stack.voided_tx_ids.join(', ')}
                        </div>
                      </div>
                    ) : null}
                  </>
                ) : (
                  <div className="chain-list">
                    {events.map((ev) => (
                      <div
                        key={ev.tx_id}
                        className={`chain-item ${
                          ev.kind === 'TX_VOIDED'
                            ? 'voided'
                            : ev.kind === 'NODE_REJECTED'
                              ? 'rejected'
                              : ''
                        }`}
                      >
                        <div className="chain-item-head">
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                            <span className="badge mono">#{ev.seq}</span>
                            <span className="mono" style={{ fontSize: 12, fontWeight: 500 }}>
                              {ev.kind}
                            </span>
                          </div>
                          <span className="mono text-muted" style={{ fontSize: 11.5 }}>
                            {shortId(ev.tx_id, 16)}
                          </span>
                        </div>
                        <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                          {describeEvent(ev)}
                        </div>
                        <div className="mono text-muted" style={{ fontSize: 11.5 }}>
                          {ev.actor_id ?? 'Hidden'} | {formatTimestamp(ev.timestamp)}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {/* Structural Parents, Informational Edges & External Refs */}
              <div className="drawer-section">
                <h3 className="drawer-section-title">Lineage and citations</h3>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                  <div>
                    <div className="kv-label" style={{ marginBottom: 4 }}>
                      Structural parents ({detail.parents.length})
                    </div>
                    {detail.parents.length === 0 ? (
                      <span className="text-muted" style={{ fontSize: 12.5 }}>
                        Root proposal (NOVEL)
                      </span>
                    ) : (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        {(detail.effective_parents ?? detail.parents).map((p) => (
                          <div
                            key={`${p.parent_node_id}-${p.parent_tx_id}`}
                            style={{ display: 'flex', alignItems: 'center', gap: 8 }}
                          >
                            <button
                              type="button"
                              className="link-btn"
                              onClick={() => onNavigateNode(p.parent_node_id)}
                            >
                              {p.parent_node_id}
                            </button>
                            <span className="mono text-muted" style={{ fontSize: 11.5 }}>
                              pinned @ {shortId(p.parent_tx_id, 14)}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>

                  {detail.informational_edges.length > 0 ? (
                    <div>
                      <div className="kv-label" style={{ marginBottom: 4 }}>
                        Informational edges ({detail.informational_edges.length})
                      </div>
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        {detail.informational_edges.map((edge, idx) => {
                          const otherId =
                            edge.source_node_id === detail.node_id
                              ? edge.target_node_id
                              : edge.source_node_id;
                          return (
                            <div
                              key={edge.edge_id ?? idx}
                              style={{
                                display: 'flex',
                                alignItems: 'center',
                                gap: 6,
                                flexWrap: 'wrap',
                                fontSize: 12,
                              }}
                            >
                              <Link2 size={13} strokeWidth={1.5} className="text-muted" />
                              <span className="badge mono">{edge.relation}</span>
                              <button
                                type="button"
                                className="link-btn"
                                onClick={() => onNavigateNode(otherId)}
                              >
                                {otherId}
                              </button>
                              {!edge.active ? (
                                <span className="text-muted">(inactive)</span>
                              ) : null}
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  ) : null}

                  {detail.external_refs.length > 0 ? (
                    <div>
                      <div className="kv-label" style={{ marginBottom: 4 }}>
                        External references ({detail.external_refs.length})
                      </div>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                        {detail.external_refs.map((ref) => (
                          <span
                            key={ref}
                            className="badge mono"
                            style={{ gap: 4 }}
                          >
                            <ExternalLink size={11} strokeWidth={1.5} />
                            <span>{ref}</span>
                          </span>
                        ))}
                      </div>
                    </div>
                  ) : null}
                </div>
              </div>

              {/* Hypothesis Payload */}
              <div className="drawer-section">
                <div className="drawer-section-head">
                  <h3 className="drawer-section-title">Hypothesis payload</h3>
                  <span className="mono text-muted" style={{ fontSize: 11.5 }}>
                    sha256: {shortHash(detail.payload_hash)}
                  </span>
                </div>
                <pre className="code-block">
                  {JSON.stringify(detail.payload, null, 2)}
                </pre>
              </div>

              {/* Artifacts */}
              <div className="drawer-section">
                <h3 className="drawer-section-title">
                  Artifacts ({detail.input_artifacts.length + detail.output_artifacts.length})
                </h3>
                {detail.input_artifacts.length === 0 &&
                detail.output_artifacts.length === 0 ? (
                  <p className="text-muted" style={{ margin: 0, fontSize: 12.5 }}>
                    No input or output artifacts attached to this node.
                  </p>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    {detail.input_artifacts.map((art) => (
                      <ArtifactPreview
                        key={`in-${art.slot}-${art.sha256}`}
                        artifact={art}
                        category="input"
                      />
                    ))}
                    {detail.output_artifacts.map((art) => (
                      <ArtifactPreview
                        key={`out-${art.slot}-${art.sha256}`}
                        artifact={art}
                        category="output"
                      />
                    ))}
                  </div>
                )}
              </div>

              {/* Open Dispute Form */}
              <div className="drawer-section">
                <div className="drawer-section-head">
                  <h3
                    className="drawer-section-title"
                    style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
                  >
                    <Gavel size={15} strokeWidth={1.5} />
                    <span>Open dispute</span>
                  </h3>
                </div>

                {!isAuthenticated ? (
                  <p className="text-muted" style={{ margin: 0, fontSize: 12.5 }}>
                    Sign in with a bearer token to open a dispute against a committed
                    transaction.
                  </p>
                ) : eligibleDisputeTargets.length === 0 ? (
                  <p className="text-muted" style={{ margin: 0, fontSize: 12.5 }}>
                    No disputable transactions yet. NODE_CREATED cannot be voided; a
                    stage transition or rejection must be committed first.
                  </p>
                ) : (
                  <form
                    onSubmit={handleOpenDispute}
                    style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
                  >
                    <label className="field">
                      <span className="field-label">Target transaction</span>
                      <select
                        className="select mono"
                        value={targetTxId}
                        onChange={(e) => setTargetTxId(e.target.value)}
                      >
                        {eligibleDisputeTargets.map((ev) => (
                          <option key={ev.tx_id} value={ev.tx_id}>
                            #{ev.seq} {ev.kind} — {shortId(ev.tx_id, 16)} ({describeEvent(ev)})
                          </option>
                        ))}
                      </select>
                    </label>

                    <label className="field">
                      <span className="field-label">Reason code</span>
                      <input
                        className="input mono"
                        type="text"
                        list="avgrs-dispute-reasons"
                        value={reasonCode}
                        onChange={(e) => setReasonCode(e.target.value)}
                        required
                      />
                      <datalist id="avgrs-dispute-reasons">
                        {DISPUTE_REASON_SUGGESTIONS.map((code) => (
                          <option key={code} value={code} />
                        ))}
                      </datalist>
                    </label>

                    <label className="field">
                      <span className="field-label">Rationale</span>
                      <textarea
                        className="textarea"
                        style={{ minHeight: 76 }}
                        placeholder="Cite specific evidence discrepancies, leakage, or rubric violations"
                        value={rationale}
                        onChange={(e) => setRationale(e.target.value)}
                        required
                      />
                    </label>

                    {disputeError ? (
                      <div className="banner banner-error" role="alert">
                        <AlertTriangle size={15} strokeWidth={1.5} />
                        <span>{disputeError}</span>
                      </div>
                    ) : null}

                    {disputeSuccess ? (
                      <div className="banner banner-info">
                        <CheckCircle2 size={15} strokeWidth={1.5} />
                        <span>{disputeSuccess}</span>
                      </div>
                    ) : null}

                    <div>
                      <button
                        type="submit"
                        className="btn btn-danger"
                        disabled={
                          disputeSubmitting ||
                          !targetTxId ||
                          !reasonCode.trim() ||
                          !rationale.trim()
                        }
                      >
                        {disputeSubmitting ? 'Opening dispute' : 'Open dispute'}
                      </button>
                    </div>
                  </form>
                )}
              </div>
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
