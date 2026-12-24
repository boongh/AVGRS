import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Gavel,
  Info,
  Lock,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react';
import { useConnection } from '../../state/connection';
import { DisputeStatusBadge, StageBadge } from '../StageBadge';
import {
  extractErrorMessage,
  formatCountdown,
  formatTimestamp,
  isStageAdvancingWorkKind,
  shortId,
  useLiveNow,
} from './format';
import type {
  DisputeResponse,
  DisputeVerdict,
  GraphNodeSummary,
  JsonObject,
  LeaseClaimResponse,
  LeaseSummary,
} from '../../api/types';
import './ops.css';

export interface BlastRadiusPanelProps {
  dispute: DisputeResponse;
  onSelectDisputeById?: (disputeId: string) => void;
  onAdjudicated: () => void;
}

const REASON_PRESETS: readonly string[] = [
  'METHODOLOGY_FLAW',
  'REPRODUCIBILITY_FAILURE',
  'DATA_LEAKAGE',
  'CLAIMS_VERIFIED',
  'INSUFFICIENT_GROUNDS',
];

const VERDICT_OPTIONS: readonly {
  value: DisputeVerdict;
  title: string;
  desc: string;
  activeClass: string;
}[] = [
  {
    value: 'DISMISS',
    title: 'Dismiss',
    desc: 'Close dispute with no rollback or taint',
    activeClass: 'active-dismiss',
  },
  {
    value: 'UPHOLD_ROLLBACK',
    title: 'Uphold rollback',
    desc: 'Void target tx and quarantine descendants',
    activeClass: 'active-rollback',
  },
  {
    value: 'UPHOLD_KILL',
    title: 'Uphold kill',
    desc: 'Reject node permanently and void lineage',
    activeClass: 'active-kill',
  },
];

export function BlastRadiusPanel({
  dispute,
  onSelectDisputeById,
  onAdjudicated,
}: BlastRadiusPanelProps) {
  const {
    client,
    health,
    me,
    isAuthenticated,
    setAuthModalOpen,
    canAdjudicateDispute,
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

  // Blast-radius state
  const [descendants, setDescendants] = useState<GraphNodeSummary[]>([]);
  const [activeLeases, setActiveLeases] = useState<LeaseSummary[]>([]);
  const [loadingBlast, setLoadingBlast] = useState<boolean>(false);
  const [blastError, setBlastError] = useState<string | null>(null);
  const [leasesRequiresAuth, setLeasesRequiresAuth] = useState<boolean>(false);

  // Adjudication form state
  const [dismissalKind, setDismissalKind] = useState<'GOOD_FAITH' | 'FRIVOLOUS'>('GOOD_FAITH');
  const [verdict, setVerdict] = useState<DisputeVerdict>('DISMISS');
  const [reasonCode, setReasonCode] = useState<string>('CLAIMS_VERIFIED');
  const [rationale, setRationale] = useState<string>('');
  const [extraReceiptJson, setExtraReceiptJson] = useState<string>('');
  const [showReceiptJson, setShowReceiptJson] = useState<boolean>(false);

  // Active claimed DISPUTE_REVIEW lease held in memory only
  const [claimedLease, setClaimedLease] = useState<LeaseClaimResponse | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  const isAuthorized = canAdjudicateDispute(dispute.direction_id);
  const isOpen = dispute.status === 'OPEN';

  // Reset form status messages when switching disputes (keep claimedLease if it matches)
  useEffect(() => {
    setActionError(null);
    setActionSuccess(null);
    setDismissalKind('GOOD_FAITH');
    setClaimedLease((prev) =>
      prev && prev.dispute_id === dispute.dispute_id ? prev : null,
    );
  }, [dispute.dispute_id]);

  // Adjust default reason code when operator changes verdict if still on a preset
  const handleSelectVerdict = (next: DisputeVerdict) => {
    setVerdict(next);
    if (
      reasonCode === '' ||
      reasonCode === 'CLAIMS_VERIFIED' ||
      reasonCode === 'METHODOLOGY_FLAW' ||
      reasonCode === 'DATA_LEAKAGE'
    ) {
      if (next === 'DISMISS') setReasonCode('CLAIMS_VERIFIED');
      else if (next === 'UPHOLD_ROLLBACK') setReasonCode('METHODOLOGY_FLAW');
      else setReasonCode('DATA_LEAKAGE');
    }
  };

  const loadBlastRadius = useCallback(async () => {
    if (dispute.status !== 'OPEN') {
      setDescendants([]);
      setActiveLeases([]);
      setBlastError(null);
      setLeasesRequiresAuth(false);
      return;
    }

    setLoadingBlast(true);
    setBlastError(null);
    setLeasesRequiresAuth(false);

    try {
      const lineage = await client.getNodeLineage(dispute.node_id, {
        direction: 'descendants',
        depth: 20,
        include_informational: false,
      });
      const descendantNodes = lineage.nodes.filter(
        (n) => n.node_id !== dispute.node_id,
      );
      setDescendants(descendantNodes);

      if (!isAuthenticated) {
        setActiveLeases([]);
        setLeasesRequiresAuth(true);
        return;
      }

      // Fetch all active leases in this direction (paginating up to 5 pages safely)
      const collected: LeaseSummary[] = [];
      let cursor: string | undefined;
      for (let page = 0; page < 5; page += 1) {
        const res = await client.listLeases({
          direction_id: dispute.direction_id,
          status: 'active',
          cursor,
          limit: 200,
        });
        collected.push(...res.items);
        if (!res.next_cursor) break;
        cursor = res.next_cursor;
      }
      setActiveLeases(collected);
    } catch (err) {
      setBlastError(extractErrorMessage(err));
    } finally {
      setLoadingBlast(false);
    }
  }, [client, dispute.direction_id, dispute.node_id, dispute.status, isAuthenticated]);

  useEffect(() => {
    void loadBlastRadius();
  }, [loadBlastRadius, clockVersion]);

  const blast = useMemo(() => {
    const descendantIds = new Set(descendants.map((n) => n.node_id));
    const descendantStageLeases: LeaseSummary[] = [];
    const descendantDisputeLeases: LeaseSummary[] = [];
    const targetStageLeases: LeaseSummary[] = [];
    const stageLeasesByNode = new Map<string, number>();

    for (const lease of activeLeases) {
      if (descendantIds.has(lease.node_id)) {
        if (isStageAdvancingWorkKind(lease.work_kind)) {
          descendantStageLeases.push(lease);
          stageLeasesByNode.set(
            lease.node_id,
            (stageLeasesByNode.get(lease.node_id) ?? 0) + 1,
          );
        } else {
          descendantDisputeLeases.push(lease);
        }
      } else if (
        lease.node_id === dispute.node_id &&
        isStageAdvancingWorkKind(lease.work_kind)
      ) {
        targetStageLeases.push(lease);
      }
    }

    return {
      descendantCount: descendants.length,
      invalidatedStageLeaseCount: descendantStageLeases.length,
      intactDisputeLeaseCount: descendantDisputeLeases.length,
      targetStageLeaseCount: targetStageLeases.length,
      stageLeasesByNode,
    };
  }, [activeLeases, descendants, dispute.node_id]);

  const buildAdjudicationReceipt = (): JsonObject | null => {
    const trimmedRationale = rationale.trim();
    let parsedExtra: JsonObject = {};
    if (showReceiptJson && extraReceiptJson.trim()) {
      try {
        const parsed = JSON.parse(extraReceiptJson) as unknown;
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          setActionError('Adjudication receipt JSON must be an object');
          return null;
        }
        parsedExtra = parsed as JsonObject;
      } catch (err) {
        setActionError(
          `Invalid receipt JSON: ${err instanceof Error ? err.message : 'parse error'}`,
        );
        return null;
      }
    }
    return {
      ...parsedExtra,
      rationale: trimmedRationale,
      verdict,
      adjudicated_via: 'avgrs-observatory-web',
      blast_radius_preview: {
        descendants: blast.descendantCount,
        descendant_stage_leases: blast.invalidatedStageLeaseCount,
      },
    };
  };

  const claimDisputeLease = async (): Promise<LeaseClaimResponse | null> => {
    const workerId = `web-arbiter-${me?.actor_id ?? 'operator'}`;
    const claimed = await client.claimLease({
      work_kind: 'DISPUTE_REVIEW',
      worker_id: workerId,
      direction_ids: [dispute.direction_id],
    });
    if (!claimed) {
      setActionError(
        'No claimable DISPUTE_REVIEW lease is currently available in this direction (it may already be leased by another arbiter)',
      );
      return null;
    }
    setClaimedLease(claimed);
    return claimed;
  };

  const handleClaimOnly = async () => {
    setActionError(null);
    setActionSuccess(null);
    setSubmitting(true);
    try {
      const claimed = await claimDisputeLease();
      if (claimed && claimed.dispute_id === dispute.dispute_id) {
        setActionSuccess(
          `Claimed DISPUTE_REVIEW lease ${shortId(claimed.lease_id, 12)} until ${formatTimestamp(claimed.lease_until)}`,
        );
      }
    } catch (err) {
      setActionError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const handleReleaseClaimed = async () => {
    if (!claimedLease) return;
    setActionError(null);
    setActionSuccess(null);
    setSubmitting(true);
    try {
      await client.releaseLease(claimedLease.lease_id, {
        claim_token: claimedLease.claim_token,
        reason: 'Operator surrendered dispute lease from Observatory UI',
        retry_after_sec: 0,
      });
      setClaimedLease(null);
      setActionSuccess('Released dispute review lease back to the queue');
      onAdjudicated();
    } catch (err) {
      setActionError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const handleClaimAndSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setActionError(null);
    setActionSuccess(null);

    const trimmedReason = reasonCode.trim();
    const trimmedRationale = rationale.trim();
    if (!trimmedReason) {
      setActionError('Enter a reason code before submitting the verdict');
      return;
    }
    if (!trimmedRationale) {
      setActionError('Enter an adjudication rationale before submitting the verdict');
      return;
    }

    const receipt = buildAdjudicationReceipt();
    if (!receipt) return;

    setSubmitting(true);
    try {
      let leaseToSubmit =
        claimedLease && claimedLease.dispute_id === dispute.dispute_id
          ? claimedLease
          : null;

      if (!leaseToSubmit) {
        const claimed = await claimDisputeLease();
        if (!claimed) return;
        if (claimed.dispute_id !== dispute.dispute_id) {
          setActionError(
            `Queue assigned dispute ${shortId(claimed.dispute_id, 12)} instead of ${shortId(dispute.dispute_id, 12)}. Switch to that dispute or release the lease before retrying.`,
          );
          return;
        }
        leaseToSubmit = claimed;
      }

      const res = await client.submitLease(leaseToSubmit.lease_id, {
        claim_token: leaseToSubmit.claim_token,
        verdict,
        reason_code: trimmedReason,
        adjudication_receipt: receipt,
        ...(verdict === 'DISMISS' ? { dismissal_kind: dismissalKind } : {}),
      });

      setClaimedLease(null);
      setRationale('');
      setActionSuccess(
        `Verdict ${verdict} committed (status: ${res.dispute_status ?? 'resolved'}, node stage: ${res.effective_stage})`,
      );
      onAdjudicated();
    } catch (err) {
      setActionError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const expiryCountdown = formatCountdown(dispute.expires_at, now);
  const leaseCountdown = claimedLease
    ? formatCountdown(claimedLease.lease_until, now)
    : null;
  const leasedWrongDispute =
    claimedLease !== null && claimedLease.dispute_id !== dispute.dispute_id;

  return (
    <aside className="panel" aria-label="Dispute details and blast-radius preview">
      <div className="panel-header">
        <div style={{ minWidth: 0 }}>
          <div className="ops-row-inline">
            <h2 className="panel-title mono">{shortId(dispute.dispute_id, 16)}</h2>
            <DisputeStatusBadge status={dispute.status} />
          </div>
          <p className="panel-subtitle">
            Contested transaction{' '}
            <span className="mono" title={dispute.target_tx_id}>
              {shortId(dispute.target_tx_id, 14)}
            </span>
          </p>
        </div>
        {isOpen ? (
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => void loadBlastRadius()}
            disabled={loadingBlast}
            title="Recalculate blast radius"
          >
            <RefreshCw size={16} strokeWidth={1.5} aria-hidden="true" />
          </button>
        ) : null}
      </div>

      <div className="panel-body ops-stack-md">
        {/* Core dispute metadata */}
        <div className="kv-grid">
          <div className="kv-item">
            <span className="kv-label">Target node</span>
            <span className="kv-value">
              <button
                type="button"
                className="link-btn"
                onClick={() => openNodeInspector(dispute.node_id, dispute.direction_id)}
              >
                {shortId(dispute.node_id, 16)}
              </button>
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">Direction</span>
            <span className="kv-value">
              <button
                type="button"
                className="link-btn"
                onClick={() => selectDirection(dispute.direction_id, true)}
              >
                {dispute.direction_id}
              </button>
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">Opened by</span>
            <span className="kv-value mono" style={{ fontSize: 12.5 }}>
              {dispute.opened_by ?? 'Hidden during review'}
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">{isOpen ? 'Expires in' : 'Resolved at'}</span>
            <span className="kv-value">
              {isOpen ? (
                <span
                  className={`ops-countdown ops-countdown-${expiryCountdown.urgency}`}
                  title={formatTimestamp(dispute.expires_at)}
                >
                  {expiryCountdown.label}
                </span>
              ) : (
                <span className="mono" style={{ fontSize: 12.5 }}>
                  {formatTimestamp(dispute.resolved_at)}
                </span>
              )}
            </span>
          </div>
        </div>

        <div className="ops-stack-sm">
          <div className="ops-row-inline">
            <span className="kv-label">Filing reason</span>
            <span className="badge mono">{dispute.reason_code}</span>
          </div>
          <p
            style={{
              margin: 0,
              fontSize: 13.5,
              color: 'var(--text-primary)',
              lineHeight: 1.5,
            }}
          >
            {dispute.rationale}
          </p>
        </div>

        {dispute.evidence_artifacts.length > 0 ? (
          <div className="ops-stack-sm">
            <span className="kv-label">
              Attached evidence ({dispute.evidence_artifacts.length})
            </span>
            <div className="ops-pill-list">
              {dispute.evidence_artifacts.map((art) => (
                <span
                  key={`${art.slot}-${art.sha256}`}
                  className="badge mono"
                  title={`${art.media_type} (${art.size_bytes} bytes) ${art.sha256}`}
                >
                  {art.slot}: {shortId(art.sha256, 10)}
                </span>
              ))}
            </div>
          </div>
        ) : null}

        {/* Taint Blast-Radius Preview (OPEN disputes) */}
        {isOpen ? (
          <section className="ops-blast-summary" aria-label="Taint blast-radius preview">
            <div className="ops-row-inline">
              <ShieldAlert size={16} strokeWidth={1.5} aria-hidden="true" />
              <span style={{ fontSize: 12.5, fontWeight: 600 }}>
                Taint blast-radius preview
              </span>
            </div>

            {loadingBlast ? (
              <p className="ops-blast-note">
                Traversing structural descendants and active leases…
              </p>
            ) : blastError ? (
              <div className="banner banner-error" role="alert">
                <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                <span>{blastError}</span>
              </div>
            ) : (
              <>
                <p className="ops-blast-headline tabular">
                  Upheld rollback will taint {blast.descendantCount}{' '}
                  {blast.descendantCount === 1 ? 'descendant' : 'descendants'} and
                  invalidate{' '}
                  {leasesRequiresAuth
                    ? 'unknown'
                    : blast.invalidatedStageLeaseCount}{' '}
                  active stage{' '}
                  {blast.invalidatedStageLeaseCount === 1 ? 'lease' : 'leases'}
                </p>

                <div className="ops-blast-metrics">
                  <div className="ops-blast-metric">
                    <span className="ops-blast-metric-val">
                      {blast.descendantCount}
                    </span>
                    <span className="ops-blast-metric-label">
                      Descendants tainted
                    </span>
                  </div>
                  <div className="ops-blast-metric">
                    <span className="ops-blast-metric-val">
                      {leasesRequiresAuth ? '—' : blast.invalidatedStageLeaseCount}
                    </span>
                    <span className="ops-blast-metric-label">
                      Stage leases invalidated
                    </span>
                  </div>
                  <div className="ops-blast-metric">
                    <span className="ops-blast-metric-val">
                      {leasesRequiresAuth ? '—' : blast.intactDisputeLeaseCount}
                    </span>
                    <span className="ops-blast-metric-label">
                      Dispute leases intact
                    </span>
                  </div>
                </div>

                <p className="ops-blast-note">
                  Descendant <span className="mono">DISPUTE_REVIEW</span> leases stay
                  intact during transitive taint quarantine; only stage-advancing leases (
                  <span className="mono">SEMANTIC_AUDIT</span>,{' '}
                  <span className="mono">EVIDENCE_RUN</span>,{' '}
                  <span className="mono">ACCEPTANCE_REVIEW</span>) are invalidated.
                  {blast.targetStageLeaseCount > 0
                    ? ` Additionally, ${blast.targetStageLeaseCount} active stage ${
                        blast.targetStageLeaseCount === 1 ? 'lease' : 'leases'
                      } on the disputed node itself will be invalidated.`
                    : ''}
                </p>

                {leasesRequiresAuth ? (
                  <div className="ops-row-inline">
                    <span className="ops-blast-note">
                      Sign in to count active descendant leases.
                    </span>
                    <button
                      type="button"
                      className="btn btn-xs"
                      onClick={() => setAuthModalOpen(true)}
                    >
                      Sign in
                    </button>
                  </div>
                ) : null}

                {descendants.length > 0 ? (
                  <div className="ops-descendant-list">
                    {descendants.map((node) => {
                      const activeStageCount =
                        blast.stageLeasesByNode.get(node.node_id) ?? 0;
                      return (
                        <div key={node.node_id} className="ops-descendant-row">
                          <div className="ops-row-inline">
                            <button
                              type="button"
                              className="link-btn"
                              onClick={() =>
                                openNodeInspector(node.node_id, node.direction_id)
                              }
                            >
                              {shortId(node.node_id, 14)}
                            </button>
                            <StageBadge
                              stage={node.effective_stage}
                              tainted={node.tainted}
                              compact
                            />
                          </div>
                          <span className="mono text-muted" style={{ fontSize: 11.5 }}>
                            {activeStageCount > 0
                              ? `${activeStageCount} active stage ${
                                  activeStageCount === 1 ? 'lease' : 'leases'
                                }`
                              : 'no active stage lease'}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                ) : null}
              </>
            )}
          </section>
        ) : (
          /* Resolved dispute summary */
          <section className="ops-stack-sm" aria-label="Resolution summary">
            <hr className="ops-divider" />
            <h3 className="ops-section-heading">Resolution record</h3>
            <div className="kv-grid">
              <div className="kv-item">
                <span className="kv-label">Resolved by</span>
                <span className="kv-value mono" style={{ fontSize: 12.5 }}>
                  {dispute.resolved_by ?? '—'}
                </span>
              </div>
              <div className="kv-item">
                <span className="kv-label">Resolution reason</span>
                <span className="kv-value mono" style={{ fontSize: 12.5 }}>
                  {dispute.resolution_reason_code ?? '—'}
                </span>
              </div>
            </div>
            {dispute.resolution_tx_ids.length > 0 ? (
              <div className="ops-stack-sm">
                <span className="kv-label">Resolution transactions</span>
                <div className="ops-pill-list">
                  {dispute.resolution_tx_ids.map((txId) => (
                    <span key={txId} className="badge mono" title={txId}>
                      {shortId(txId, 16)}
                    </span>
                  ))}
                </div>
              </div>
            ) : null}
          </section>
        )}

        {/* Role-gated Adjudication Workbench */}
        {isOpen ? (
          <>
            <hr className="ops-divider" />
            {!isAuthorized ? (
              <div className="banner" role="note">
                <Lock size={16} strokeWidth={1.5} aria-hidden="true" />
                <div>
                  <strong>Read-only view</strong>
                  <div className="text-secondary" style={{ marginTop: 2 }}>
                    Adjudicating disputes requires <span className="mono">SYSTEM_ADMIN</span>,{' '}
                    <span className="mono">DISPUTE_ARBITER</span>, or Direction admin
                    permissions.
                  </div>
                </div>
              </div>
            ) : (
              <form className="ops-stack-md" onSubmit={(e) => void handleClaimAndSubmit(e)}>
                <div className="ops-row-inline" style={{ justifyContent: 'space-between' }}>
                  <div className="ops-row-inline">
                    <Gavel size={16} strokeWidth={1.5} aria-hidden="true" />
                    <h3 className="ops-section-heading">Arbiter adjudication</h3>
                  </div>
                  {claimedLease && !leasedWrongDispute && leaseCountdown ? (
                    <span className="badge badge-ok mono">
                      Lease held ({leaseCountdown.label})
                    </span>
                  ) : null}
                </div>

                {leasedWrongDispute && claimedLease ? (
                  <div className="banner banner-warn" role="alert">
                    <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                    <div className="ops-stack-sm">
                      <span>
                        Pull queue leased dispute{' '}
                        <span className="mono">{shortId(claimedLease.dispute_id, 14)}</span>{' '}
                        instead of this dispute.
                      </span>
                      <div className="ops-row-inline">
                        {claimedLease.dispute_id && onSelectDisputeById ? (
                          <button
                            type="button"
                            className="btn btn-xs"
                            onClick={() =>
                              onSelectDisputeById(claimedLease.dispute_id!)
                            }
                          >
                            Switch to leased dispute
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="btn btn-xs"
                          disabled={submitting}
                          onClick={() => void handleReleaseClaimed()}
                        >
                          Release lease
                        </button>
                      </div>
                    </div>
                  </div>
                ) : null}

                {actionError ? (
                  <div className="banner banner-error" role="alert">
                    <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                    <span>{actionError}</span>
                  </div>
                ) : null}

                {actionSuccess ? (
                  <div className="banner banner-info" role="status">
                    <CheckCircle2 size={16} strokeWidth={1.5} aria-hidden="true" />
                    <span>{actionSuccess}</span>
                  </div>
                ) : null}

                <div className="field">
                  <span className="field-label">Verdict</span>
                  <div className="ops-verdict-grid" role="radiogroup" aria-label="Dispute verdict">
                    {VERDICT_OPTIONS.map((opt) => (
                      <button
                        key={opt.value}
                        type="button"
                        role="radio"
                        aria-checked={verdict === opt.value}
                        className={`ops-verdict-option ${
                          verdict === opt.value ? opt.activeClass : ''
                        }`}
                        onClick={() => handleSelectVerdict(opt.value)}
                      >
                        <span className="ops-verdict-title">{opt.title}</span>
                        <span className="ops-verdict-desc">{opt.desc}</span>
                      </button>
                    ))}
                  </div>
                </div>

                {verdict === 'DISMISS' && (
                  <label className="field">
                    <span className="field-label">Dismissal kind</span>
                    <select
                      className="input"
                      value={dismissalKind}
                      onChange={(e) => setDismissalKind(e.target.value === 'FRIVOLOUS' ? 'FRIVOLOUS' : 'GOOD_FAITH')}
                    >
                      <option value="GOOD_FAITH">Good faith</option>
                      <option value="FRIVOLOUS">Frivolous (penalizes the challenger)</option>
                    </select>
                  </label>
                )}

                <div className="field">
                  <label className="field-label" htmlFor="dispute-reason-code">
                    Reason code
                  </label>
                  <input
                    id="dispute-reason-code"
                    type="text"
                    className="input mono"
                    value={reasonCode}
                    onChange={(e) => setReasonCode(e.target.value)}
                    placeholder="METHODOLOGY_FLAW"
                    required
                  />
                  <div className="ops-pill-list" style={{ marginTop: 4 }}>
                    {REASON_PRESETS.map((preset) => (
                      <button
                        key={preset}
                        type="button"
                        className="ops-dir-pill"
                        onClick={() => setReasonCode(preset)}
                      >
                        {preset}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="field">
                  <label className="field-label" htmlFor="dispute-rationale">
                    Adjudication rationale
                  </label>
                  <textarea
                    id="dispute-rationale"
                    className="textarea"
                    value={rationale}
                    onChange={(e) => setRationale(e.target.value)}
                    placeholder="Record evidence review findings and basis for this verdict"
                    required
                  />
                </div>

                <div className="field">
                  <button
                    type="button"
                    className="btn btn-ghost btn-xs"
                    style={{ alignSelf: 'flex-start' }}
                    onClick={() => setShowReceiptJson((prev) => !prev)}
                  >
                    <Info size={16} strokeWidth={1.5} aria-hidden="true" />
                    {showReceiptJson
                      ? 'Hide additional receipt JSON'
                      : 'Add structured receipt JSON fields'}
                  </button>
                  {showReceiptJson ? (
                    <textarea
                      className="textarea mono"
                      style={{ fontSize: 12, minHeight: 72 }}
                      value={extraReceiptJson}
                      onChange={(e) => setExtraReceiptJson(e.target.value)}
                      placeholder='{"reviewed_artifacts": [], "confidence": "high"}'
                    />
                  ) : null}
                </div>

                <div className="ops-row-inline" style={{ justifyContent: 'space-between' }}>
                  <div className="ops-row-inline">
                    <button
                      type="submit"
                      className={`btn ${
                        verdict === 'UPHOLD_KILL' ? 'btn-danger' : 'btn-primary'
                      }`}
                      disabled={submitting || leasedWrongDispute}
                    >
                      {submitting
                        ? 'Submitting…'
                        : claimedLease && !leasedWrongDispute
                          ? `Submit ${verdict}`
                          : `Claim and submit ${verdict}`}
                    </button>

                    {!claimedLease ? (
                      <button
                        type="button"
                        className="btn"
                        disabled={submitting}
                        onClick={() => void handleClaimOnly()}
                      >
                        Claim lease only
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn"
                        disabled={submitting}
                        onClick={() => void handleReleaseClaimed()}
                      >
                        Release lease
                      </button>
                    )}
                  </div>
                </div>
              </form>
            )}
          </>
        ) : null}
      </div>
    </aside>
  );
}
