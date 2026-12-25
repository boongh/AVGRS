import { useEffect, useState, type FormEvent } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Gavel,
  GitCommitHorizontal,
  Lock,
} from 'lucide-react';
import { useConnection } from '../../state/connection';
import {
  extractErrorMessage,
  formatCountdown,
  formatTimestamp,
  shortId,
  useLiveNow,
} from './format';
import type {
  AuditVerdict,
  JsonObject,
  LeaseClaimResponse,
  RepinResponse,
  RepinReviewSubmission,
  RepinStatus,
} from '../../api/types';
import './ops.css';

const REPIN_STATUS_META: Record<RepinStatus, { label: string; tone: string }> = {
  OPEN: { label: 'Open', tone: 'badge-warn' },
  APPROVED: { label: 'Approved', tone: 'badge-ok' },
  DENIED: { label: 'Denied', tone: 'badge-danger' },
  EXPIRED: { label: 'Expired', tone: '' },
  SUPERSEDED: { label: 'Superseded', tone: '' },
};

export function RepinStatusBadge({ status }: { status: RepinStatus }) {
  const meta = REPIN_STATUS_META[status];
  return <span className={`badge ${meta.tone}`}>{meta.label}</span>;
}

const DEFAULT_DIFF_RECEIPT = JSON.stringify(
  {
    notes: '',
    verified_compatibility: true,
  },
  null,
  2,
);

const REASON_PRESETS: readonly string[] = [
  'PARENT_SEMANTIC_COMPATIBLE',
  'PARENT_DRIFT_INCOMPATIBLE',
  'PARENT_CONTRACT_BROKEN',
  'EQUIVALENT_REDO_COMMIT',
];

export interface RepinAdjudicationPanelProps {
  repin: RepinResponse;
  onSelectRepinById?: (repinId: string) => void;
  onResolved: () => void;
}

function leaseMatchesRepin(lease: LeaseClaimResponse, repin: RepinResponse): boolean {
  if (lease.repin?.repin_id) {
    return lease.repin.repin_id === repin.repin_id;
  }
  return lease.node_id === repin.node_id && lease.direction_id === repin.direction_id;
}

export function RepinAdjudicationPanel({
  repin,
  onSelectRepinById,
  onResolved,
}: RepinAdjudicationPanelProps) {
  const {
    client,
    health,
    me,
    canAdjudicateDispute,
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

  // Active claimed REPIN_REVIEW lease held in memory only
  const [claimedLease, setClaimedLease] = useState<LeaseClaimResponse | null>(null);
  const [verdict, setVerdict] = useState<AuditVerdict>('PASS');
  const [reasonCode, setReasonCode] = useState<string>('');
  const [diffReceiptText, setDiffReceiptText] = useState<string>(DEFAULT_DIFF_RECEIPT);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  const isAuthorized = canAdjudicateDispute(repin.direction_id);
  const isOpen = repin.status === 'OPEN';

  // Reset form messages when switching re-pins (preserve claimedLease if it matches)
  useEffect(() => {
    setActionError(null);
    setActionSuccess(null);
    setVerdict('PASS');
    setReasonCode('');
    setDiffReceiptText(DEFAULT_DIFF_RECEIPT);
    setClaimedLease((prev) =>
      prev && leaseMatchesRepin(prev, repin) ? prev : null,
    );
  }, [repin.repin_id, repin.node_id, repin.direction_id]);

  const handleSelectVerdict = (next: AuditVerdict) => {
    setVerdict(next);
    if (
      reasonCode === '' ||
      reasonCode === 'PARENT_SEMANTIC_COMPATIBLE' ||
      reasonCode === 'PARENT_DRIFT_INCOMPATIBLE'
    ) {
      setReasonCode(
        next === 'PASS'
          ? 'PARENT_SEMANTIC_COMPATIBLE'
          : 'PARENT_DRIFT_INCOMPATIBLE',
      );
    }
  };

  const handleClaimLease = async () => {
    setActionError(null);
    setActionSuccess(null);
    setSubmitting(true);
    try {
      const workerId = `web-arbiter-${me?.actor_id ?? 'operator'}`;
      const claimed = await client.claimLease({
        work_kind: 'REPIN_REVIEW',
        worker_id: workerId,
        direction_ids: [repin.direction_id],
      });
      if (!claimed) {
        setActionError(
          'No claimable REPIN_REVIEW lease is currently available in this direction (it may already be leased by another arbiter or restricted by role separation).',
        );
        return;
      }
      setClaimedLease(claimed);
      if (leaseMatchesRepin(claimed, repin)) {
        setActionSuccess(
          `Claimed REPIN_REVIEW lease ${shortId(claimed.lease_id, 14)} until ${formatTimestamp(claimed.lease_until)}`,
        );
      }
    } catch (err) {
      setActionError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const handleReleaseLease = async () => {
    if (!claimedLease) return;
    setActionError(null);
    setActionSuccess(null);
    setSubmitting(true);
    try {
      await client.releaseLease(claimedLease.lease_id, {
        claim_token: claimedLease.claim_token,
        reason: 'Operator surrendered re-pin review lease from Observatory UI',
        retry_after_sec: 0,
      });
      setClaimedLease(null);
      setActionSuccess('Released REPIN_REVIEW lease back to the queue');
      onResolved();
    } catch (err) {
      setActionError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmitVerdict = async (e: FormEvent) => {
    e.preventDefault();
    if (!claimedLease || !leaseMatchesRepin(claimedLease, repin)) {
      setActionError('Claim the REPIN_REVIEW lease for this re-pin request first.');
      return;
    }
    setActionError(null);
    setActionSuccess(null);

    let parsedReceipt: JsonObject;
    try {
      const parsed = JSON.parse(diffReceiptText) as unknown;
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setActionError('Diff receipt must be a valid JSON object.');
        return;
      }
      parsedReceipt = parsed as JsonObject;
    } catch (err) {
      setActionError(
        `Invalid diff receipt JSON: ${err instanceof Error ? err.message : 'parse error'}`,
      );
      return;
    }

    const trimmedReason = reasonCode.trim();
    const payload: RepinReviewSubmission = {
      claim_token: claimedLease.claim_token,
      verdict,
      target_parent_node_id: repin.parent_node_id,
      old_parent_tx_id: repin.old_parent_tx_id,
      new_parent_tx_id: repin.new_parent_tx_id,
      diff_receipt: parsedReceipt,
      ...(trimmedReason ? { reason_code: trimmedReason } : {}),
    };

    setSubmitting(true);
    try {
      const res = await client.submitLease(claimedLease.lease_id, payload);
      setClaimedLease(null);
      setActionSuccess(
        `Re-pin verdict ${verdict} committed (outcome: ${res.gate_outcome}, node stage: ${res.effective_stage})`,
      );
      onResolved();
    } catch (err) {
      setActionError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const expiryCountdown = formatCountdown(repin.expires_at, now);
  const leaseCountdown = claimedLease
    ? formatCountdown(claimedLease.lease_until, now)
    : null;
  const leasedWrongRepin =
    claimedLease !== null && !leaseMatchesRepin(claimedLease, repin);
  const leasedMatchingRepin =
    claimedLease !== null && leaseMatchesRepin(claimedLease, repin);

  return (
    <aside className="panel" aria-label="Re-pin details and adjudication workbench">
      <div className="panel-header">
        <div style={{ minWidth: 0 }}>
          <div className="ops-row-inline">
            <h2 className="panel-title mono" title={repin.repin_id}>
              {shortId(repin.repin_id, 18)}
            </h2>
            <RepinStatusBadge status={repin.status} />
          </div>
          <p className="panel-subtitle">
            Structural parent re-pin request
            {isOpen ? (
              <>
                {' · '}
                <span
                  className={`ops-countdown ops-countdown-${expiryCountdown.urgency}`}
                  title={`Expires ${formatTimestamp(repin.expires_at)}`}
                >
                  {expiryCountdown.label}
                </span>
              </>
            ) : null}
          </p>
        </div>
      </div>

      <div className="panel-body ops-stack-md">
        {/* Visual Parent Pin Diff Box */}
        <section
          aria-label="Parent pin diff"
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--space-3)',
            padding: 'var(--space-4)',
            borderRadius: 'var(--radius-md)',
            border: '1px solid var(--border-default)',
            background: 'var(--bg-elevated)',
          }}
        >
          <div className="ops-row-inline" style={{ justifyContent: 'space-between' }}>
            <div className="ops-row-inline">
              <GitCommitHorizontal size={16} strokeWidth={1.5} aria-hidden="true" />
              <span style={{ fontSize: 12.5, fontWeight: 600 }}>Parent pin diff</span>
            </div>
            <button
              type="button"
              className="link-btn"
              title={`Inspect parent node ${repin.parent_node_id}`}
              onClick={() => openNodeInspector(repin.parent_node_id, repin.direction_id)}
            >
              Parent: {shortId(repin.parent_node_id, 16)}
            </button>
          </div>

          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'minmax(0, 1fr) auto minmax(0, 1fr)',
              alignItems: 'center',
              gap: 'var(--space-2)',
            }}
          >
            <div
              style={{
                padding: 'var(--space-2) var(--space-3)',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--danger-border)',
                background: 'var(--diff-before-bg)',
                display: 'flex',
                flexDirection: 'column',
                gap: 2,
                minWidth: 0,
              }}
            >
              <span style={{ fontSize: 11, fontWeight: 500, color: 'var(--danger-fg)' }}>
                Old parent tx
              </span>
              <span
                className="mono truncate"
                style={{ fontSize: 12, color: 'var(--danger-fg)' }}
                title={repin.old_parent_tx_id}
              >
                {shortId(repin.old_parent_tx_id, 16)}
              </span>
            </div>

            <ArrowRight
              size={16}
              strokeWidth={1.5}
              className="text-muted"
              aria-hidden="true"
            />

            <div
              style={{
                padding: 'var(--space-2) var(--space-3)',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--ok-border)',
                background: 'var(--diff-after-bg)',
                display: 'flex',
                flexDirection: 'column',
                gap: 2,
                minWidth: 0,
              }}
            >
              <span style={{ fontSize: 11, fontWeight: 500, color: 'var(--ok-fg)' }}>
                New parent tx
              </span>
              <span
                className="mono truncate"
                style={{ fontSize: 12, color: 'var(--ok-fg)' }}
                title={repin.new_parent_tx_id}
              >
                {shortId(repin.new_parent_tx_id, 16)}
              </span>
            </div>
          </div>

          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              flexWrap: 'wrap',
              gap: 'var(--space-2)',
              paddingTop: 'var(--space-2)',
              borderTop: '1px solid var(--border-subtle)',
              fontSize: 12,
            }}
          >
            <div className="ops-row-inline">
              <span className="text-muted">Child node:</span>
              <button
                type="button"
                className="link-btn"
                title={`Inspect child node ${repin.node_id}`}
                onClick={() => openNodeInspector(repin.node_id, repin.direction_id)}
              >
                {shortId(repin.node_id, 16)}
              </button>
            </div>
            <div className="ops-row-inline">
              <span className="text-muted">Child head tx:</span>
              <span
                className="mono text-secondary"
                title={repin.child_head_tx_id}
              >
                {shortId(repin.child_head_tx_id, 14)}
              </span>
            </div>
          </div>
        </section>

        {/* Metadata Grid */}
        <div className="kv-grid">
          <div className="kv-item">
            <span className="kv-label">Direction</span>
            <span className="kv-value">
              <button
                type="button"
                className="link-btn"
                onClick={() => selectDirection(repin.direction_id, true)}
              >
                {repin.direction_id}
              </button>
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">Requested by</span>
            <span className="kv-value mono" style={{ fontSize: 12.5 }}>
              {repin.requested_by}
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">Created</span>
            <span className="kv-value mono" style={{ fontSize: 12.5 }}>
              {formatTimestamp(repin.created_at)}
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">{isOpen ? 'Expires in' : 'Expires at'}</span>
            <span className="kv-value">
              {isOpen ? (
                <span
                  className={`ops-countdown ops-countdown-${expiryCountdown.urgency}`}
                  title={formatTimestamp(repin.expires_at)}
                >
                  {expiryCountdown.label}
                </span>
              ) : (
                <span className="mono" style={{ fontSize: 12.5 }}>
                  {formatTimestamp(repin.expires_at)}
                </span>
              )}
            </span>
          </div>
        </div>

        <div className="ops-stack-sm">
          <span className="kv-label">Rationale</span>
          <p
            style={{
              margin: 0,
              fontSize: 13.5,
              color: 'var(--text-primary)',
              lineHeight: 1.5,
            }}
          >
            {repin.rationale}
          </p>
        </div>

        {/* Resolution details when not OPEN */}
        {!isOpen ? (
          <section className="ops-stack-sm" aria-label="Re-pin resolution record">
            <hr className="ops-divider" />
            <h3 className="ops-section-heading">Resolution record</h3>
            <div className="kv-grid">
              <div className="kv-item">
                <span className="kv-label">Resolved by</span>
                <span className="kv-value mono" style={{ fontSize: 12.5 }}>
                  {repin.resolved_by ?? '—'}
                </span>
              </div>
              <div className="kv-item">
                <span className="kv-label">Resolved at</span>
                <span className="kv-value mono" style={{ fontSize: 12.5 }}>
                  {formatTimestamp(repin.resolved_at)}
                </span>
              </div>
              <div className="kv-item">
                <span className="kv-label">Resolution tx</span>
                <span
                  className="kv-value mono"
                  style={{ fontSize: 12.5 }}
                  title={repin.resolution_tx_id ?? undefined}
                >
                  {shortId(repin.resolution_tx_id, 16)}
                </span>
              </div>
              <div className="kv-item">
                <span className="kv-label">Reason code</span>
                <span className="kv-value mono" style={{ fontSize: 12.5 }}>
                  {repin.reason_code ?? '—'}
                </span>
              </div>
            </div>
          </section>
        ) : null}

        {/* Adjudication workflow (OPEN only) */}
        {isOpen ? (
          <>
            <hr className="ops-divider" />
            {!isAuthorized ? (
              <div className="banner" role="note">
                <Lock size={16} strokeWidth={1.5} aria-hidden="true" />
                <div>
                  <strong>Read-only view</strong>
                  <div className="text-secondary" style={{ marginTop: 2 }}>
                    Adjudicating structural re-pin requests requires{' '}
                    <span className="mono">SYSTEM_ADMIN</span>,{' '}
                    <span className="mono">DISPUTE_ARBITER</span>, or Direction admin
                    permissions.
                  </div>
                </div>
              </div>
            ) : (
              <div className="ops-stack-md">
                <div className="ops-row-inline" style={{ justifyContent: 'space-between' }}>
                  <div className="ops-row-inline">
                    <Gavel size={16} strokeWidth={1.5} aria-hidden="true" />
                    <h3 className="ops-section-heading">Re-pin adjudication</h3>
                  </div>
                  {leasedMatchingRepin && leaseCountdown ? (
                    <span className="badge badge-ok mono" title={claimedLease.lease_id}>
                      Lease {shortId(claimedLease.lease_id, 10)} ({leaseCountdown.label})
                    </span>
                  ) : null}
                </div>

                {leasedWrongRepin && claimedLease ? (
                  <div className="banner banner-warn" role="alert">
                    <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
                    <div className="ops-stack-sm">
                      <span>
                        Pull queue leased re-pin{' '}
                        <span className="mono">
                          {shortId(
                            claimedLease.repin?.repin_id ?? claimedLease.node_id,
                            14,
                          )}
                        </span>{' '}
                        instead of this request.
                      </span>
                      <div className="ops-row-inline">
                        {claimedLease.repin?.repin_id && onSelectRepinById ? (
                          <button
                            type="button"
                            className="btn btn-xs"
                            onClick={() =>
                              onSelectRepinById(claimedLease.repin!.repin_id)
                            }
                          >
                            Switch to leased re-pin
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="btn btn-xs"
                          disabled={submitting}
                          onClick={() => void handleReleaseLease()}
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

                {!claimedLease ? (
                  <div className="ops-stack-sm">
                    <p
                      className="text-secondary"
                      style={{ margin: 0, fontSize: 12.5, lineHeight: 1.45 }}
                    >
                      Claim a <span className="mono">REPIN_REVIEW</span> lease in{' '}
                      <span className="mono">{repin.direction_id}</span> to inspect
                      parent compatibility and record your approval or denial.
                    </p>
                    <div>
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={submitting}
                        onClick={() => void handleClaimLease()}
                      >
                        {submitting ? 'Claiming lease…' : 'Claim REPIN_REVIEW lease'}
                      </button>
                    </div>
                  </div>
                ) : leasedMatchingRepin ? (
                  <form
                    className="ops-stack-md"
                    onSubmit={(e) => void handleSubmitVerdict(e)}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        flexWrap: 'wrap',
                        gap: 'var(--space-2)',
                        padding: 'var(--space-2) var(--space-3)',
                        borderRadius: 'var(--radius-sm)',
                        border: '1px solid var(--border-default)',
                        background: 'var(--bg-elevated)',
                        fontSize: 12,
                      }}
                    >
                      <div className="ops-row-inline">
                        <span className="text-muted">Active lease:</span>
                        <span className="mono" title={claimedLease.lease_id}>
                          {shortId(claimedLease.lease_id, 16)}
                        </span>
                        {leaseCountdown ? (
                          <span
                            className={`ops-countdown ops-countdown-${leaseCountdown.urgency}`}
                            title={`Lease expires ${formatTimestamp(claimedLease.lease_until)}`}
                          >
                            {leaseCountdown.label}
                          </span>
                        ) : null}
                      </div>
                      <button
                        type="button"
                        className="btn btn-xs"
                        disabled={submitting}
                        onClick={() => void handleReleaseLease()}
                      >
                        Release lease
                      </button>
                    </div>

                    <div className="field">
                      <span className="field-label">Verdict</span>
                      <div
                        role="radiogroup"
                        aria-label="Re-pin review verdict"
                        style={{
                          display: 'grid',
                          gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
                          gap: 'var(--space-2)',
                        }}
                      >
                        <button
                          type="button"
                          role="radio"
                          aria-checked={verdict === 'PASS'}
                          className="ops-verdict-option"
                          style={
                            verdict === 'PASS'
                              ? {
                                  borderColor: 'var(--ok-border)',
                                  background: 'var(--ok-bg)',
                                }
                              : undefined
                          }
                          onClick={() => handleSelectVerdict('PASS')}
                        >
                          <span className="ops-verdict-title">PASS — Approve re-pin</span>
                          <span className="ops-verdict-desc">
                            Commit PARENT_REPINNED and restore structural lineage
                          </span>
                        </button>
                        <button
                          type="button"
                          role="radio"
                          aria-checked={verdict === 'FAIL'}
                          className={`ops-verdict-option ${
                            verdict === 'FAIL' ? 'active-kill' : ''
                          }`}
                          onClick={() => handleSelectVerdict('FAIL')}
                        >
                          <span className="ops-verdict-title">FAIL — Deny re-pin</span>
                          <span className="ops-verdict-desc">
                            Reject re-pin request; child remains quarantined
                          </span>
                        </button>
                      </div>
                    </div>

                    <div className="field">
                      <label className="field-label" htmlFor="repin-reason-code">
                        Reason code (optional)
                      </label>
                      <input
                        id="repin-reason-code"
                        type="text"
                        className="input mono"
                        value={reasonCode}
                        onChange={(e) => setReasonCode(e.target.value)}
                        placeholder="PARENT_SEMANTIC_COMPATIBLE or PARENT_DRIFT_INCOMPATIBLE"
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
                      <label className="field-label" htmlFor="repin-diff-receipt">
                        Diff receipt (JSON object)
                      </label>
                      <textarea
                        id="repin-diff-receipt"
                        className="textarea mono"
                        style={{ fontSize: 12, minHeight: 88 }}
                        value={diffReceiptText}
                        onChange={(e) => setDiffReceiptText(e.target.value)}
                        required
                      />
                    </div>

                    <div className="ops-row-inline">
                      <button
                        type="submit"
                        className={`btn ${
                          verdict === 'FAIL' ? 'btn-danger' : 'btn-primary'
                        }`}
                        disabled={submitting}
                      >
                        {submitting ? 'Submitting…' : 'Submit re-pin verdict'}
                      </button>
                    </div>
                  </form>
                ) : null}
              </div>
            )}
          </>
        ) : null}
      </div>
    </aside>
  );
}
