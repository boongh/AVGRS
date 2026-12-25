import { useEffect, useState } from 'react';
import { AlertCircle, CheckCircle2, Lock, RotateCcw, Save } from 'lucide-react';
import { ApiError } from '../../api/client';
import type {
  DirectionResponse,
  UpdateDirectionConfigRequest,
} from '../../api/types';
import { useConnection } from '../../state/connection';
import { formatDuration } from './formatters';

export interface DirectionConfigPanelProps {
  direction: DirectionResponse;
  onUpdated: (updated: DirectionResponse) => void;
}

interface ConfigFormState {
  proposal_sec: string;
  verified_sec: string;
  evidenced_sec: string;
  appeal_cooldown_sec: string;
  dispute_ttl: string;
  max_voids_per_node: string;
  max_concurrent_leases: string;
  max_lease_ttl: string;
  description: string;
}

function toFormState(d: DirectionResponse): ConfigFormState {
  return {
    proposal_sec: String(d.stage_ttls.proposal_sec),
    verified_sec: String(d.stage_ttls.verified_sec),
    evidenced_sec: String(d.stage_ttls.evidenced_sec),
    appeal_cooldown_sec: String(d.appeal_cooldown_sec),
    dispute_ttl: String(d.dispute_ttl),
    max_voids_per_node: String(d.max_voids_per_node),
    max_concurrent_leases: String(d.max_concurrent_leases),
    max_lease_ttl: String(d.max_lease_ttl),
    description: d.description,
  };
}

export function DirectionConfigPanel({
  direction,
  onUpdated,
}: DirectionConfigPanelProps) {
  const { client } = useConnection();
  const [form, setForm] = useState<ConfigFormState>(() => toFormState(direction));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);

  useEffect(() => {
    setForm(toFormState(direction));
    setError(null);
    setSavedNotice(null);
  }, [direction]);

  const setField = (key: keyof ConfigFormState, value: string) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    setSavedNotice(null);
  };

  const proposalSec = Number(form.proposal_sec);
  const verifiedSec = Number(form.verified_sec);
  const evidencedSec = Number(form.evidenced_sec);
  const appealCooldownSec = Number(form.appeal_cooldown_sec);
  const disputeTtl = Number(form.dispute_ttl);
  const maxVoidsPerNode = Number(form.max_voids_per_node);
  const maxConcurrentLeases = Number(form.max_concurrent_leases);
  const maxLeaseTtl = Number(form.max_lease_ttl);

  const validationError = (() => {
    if (!Number.isFinite(proposalSec) || proposalSec <= 0) {
      return 'Proposal TTL must be a positive number of seconds';
    }
    if (!Number.isFinite(verifiedSec) || verifiedSec <= 0) {
      return 'Verified TTL must be a positive number of seconds';
    }
    if (!Number.isFinite(evidencedSec) || evidencedSec <= 0) {
      return 'Evidenced TTL must be a positive number of seconds';
    }
    if (!Number.isFinite(appealCooldownSec) || appealCooldownSec < 0) {
      return 'Appeal cooldown must be 0 or greater';
    }
    if (!Number.isFinite(disputeTtl) || disputeTtl <= 0) {
      return 'Dispute TTL must be a positive number of seconds';
    }
    if (!Number.isInteger(maxVoidsPerNode) || maxVoidsPerNode < 0) {
      return 'Max voids per node must be a non-negative integer';
    }
    if (!Number.isInteger(maxConcurrentLeases) || maxConcurrentLeases < 1) {
      return 'Max concurrent leases must be an integer >= 1';
    }
    if (!Number.isFinite(maxLeaseTtl) || maxLeaseTtl <= 0) {
      return 'Max lease TTL must be a positive number of seconds';
    }
    return null;
  })();

  const isDirty =
    proposalSec !== direction.stage_ttls.proposal_sec ||
    verifiedSec !== direction.stage_ttls.verified_sec ||
    evidencedSec !== direction.stage_ttls.evidenced_sec ||
    appealCooldownSec !== direction.appeal_cooldown_sec ||
    disputeTtl !== direction.dispute_ttl ||
    maxVoidsPerNode !== direction.max_voids_per_node ||
    maxConcurrentLeases !== direction.max_concurrent_leases ||
    maxLeaseTtl !== direction.max_lease_ttl ||
    form.description !== direction.description;

  const loweringVoidCap =
    Number.isInteger(maxVoidsPerNode) && maxVoidsPerNode < direction.max_voids_per_node;

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (validationError || !isDirty) return;
    setSaving(true);
    setError(null);
    setSavedNotice(null);

    const patch: UpdateDirectionConfigRequest = {};
    if (
      proposalSec !== direction.stage_ttls.proposal_sec ||
      verifiedSec !== direction.stage_ttls.verified_sec ||
      evidencedSec !== direction.stage_ttls.evidenced_sec
    ) {
      patch.stage_ttls = {
        proposal_sec: proposalSec,
        verified_sec: verifiedSec,
        evidenced_sec: evidencedSec,
      };
    }
    if (appealCooldownSec !== direction.appeal_cooldown_sec) {
      patch.appeal_cooldown_sec = appealCooldownSec;
    }
    if (disputeTtl !== direction.dispute_ttl) {
      patch.dispute_ttl = disputeTtl;
    }
    if (maxVoidsPerNode !== direction.max_voids_per_node) {
      patch.max_voids_per_node = maxVoidsPerNode;
    }
    if (maxConcurrentLeases !== direction.max_concurrent_leases) {
      patch.max_concurrent_leases = maxConcurrentLeases;
    }
    if (maxLeaseTtl !== direction.max_lease_ttl) {
      patch.max_lease_ttl = maxLeaseTtl;
    }
    if (form.description !== direction.description) {
      patch.description = form.description;
    }

    try {
      const updated = await client.updateDirectionConfig(direction.direction_id, patch);
      onUpdated(updated);
      setSavedNotice('Prospective operational config updated');
    } catch (err) {
      if (err instanceof ApiError) {
        setError(`${err.code}: ${err.message}`);
      } else if (err instanceof Error) {
        setError(err.message);
      } else {
        setError('Failed to save configuration');
      }
    } finally {
      setSaving(false);
    }
  };

  const roleSeparationMode = direction.role_separation_mode ?? 'NONE';
  const proposerCanEvidence = direction.proposer_can_evidence ?? true;
  const requiredAcceptanceCount = direction.required_acceptance_count ?? 1;
  const creditSettlementMode = direction.credit_settlement_mode ?? 'ON_TERMINAL';
  const blindReviewLeases = direction.blind_review_leases ?? false;
  const rejectedUnsealDelaySec = direction.rejected_unseal_delay_sec ?? 0;
  const blindRedactedPointers = direction.blind_redacted_pointers ?? [];

  return (
    <form
      onSubmit={handleSave}
      style={{ display: 'flex', flexDirection: 'column', gap: 20 }}
    >
      <div>
        <h3 className="config-section-title">Stage deadlines (seconds)</h3>
        <div className="config-grid">
          <label className="field">
            <span className="field-label">Proposal TTL (proposal_sec)</span>
            <input
              className="input mono"
              type="number"
              min="1"
              step="any"
              value={form.proposal_sec}
              onChange={(e) => setField('proposal_sec', e.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">Verified TTL (verified_sec)</span>
            <input
              className="input mono"
              type="number"
              min="1"
              step="any"
              value={form.verified_sec}
              onChange={(e) => setField('verified_sec', e.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">Evidenced TTL (evidenced_sec)</span>
            <input
              className="input mono"
              type="number"
              min="1"
              step="any"
              value={form.evidenced_sec}
              onChange={(e) => setField('evidenced_sec', e.target.value)}
            />
          </label>
        </div>
      </div>

      <div>
        <h3 className="config-section-title">Dispute and lease governance</h3>
        <div className="config-grid">
          <label className="field">
            <span className="field-label">Appeal cooldown (sec)</span>
            <input
              className="input mono"
              type="number"
              min="0"
              step="any"
              value={form.appeal_cooldown_sec}
              onChange={(e) => setField('appeal_cooldown_sec', e.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">Dispute TTL (sec)</span>
            <input
              className="input mono"
              type="number"
              min="1"
              step="any"
              value={form.dispute_ttl}
              onChange={(e) => setField('dispute_ttl', e.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">Max voids per node</span>
            <input
              className="input mono"
              type="number"
              min="0"
              step="1"
              value={form.max_voids_per_node}
              onChange={(e) => setField('max_voids_per_node', e.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">Max concurrent leases</span>
            <input
              className="input mono"
              type="number"
              min="1"
              step="1"
              value={form.max_concurrent_leases}
              onChange={(e) => setField('max_concurrent_leases', e.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">Max lease TTL (sec)</span>
            <input
              className="input mono"
              type="number"
              min="1"
              step="any"
              value={form.max_lease_ttl}
              onChange={(e) => setField('max_lease_ttl', e.target.value)}
            />
          </label>
        </div>
      </div>

      <label className="field">
        <span className="field-label">Description</span>
        <textarea
          className="textarea"
          style={{ minHeight: 72 }}
          value={form.description}
          onChange={(e) => setField('description', e.target.value)}
        />
      </label>

      {loweringVoidCap ? (
        <div className="banner banner-warn">
          <AlertCircle size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
          <div>
            Lowering max_voids_per_node transitions open disputes on nodes at or above the
            new cap to SUPERSEDED and invalidates their DISPUTE_REVIEW leases.
          </div>
        </div>
      ) : null}

      <div className="immutable-policy-box">
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            marginBottom: 12,
          }}
        >
          <Lock size={14} strokeWidth={1.5} className="text-muted" />
          <span style={{ fontSize: 13, fontWeight: 600 }}>
            Immutable contract policy (read-only)
          </span>
        </div>
        <div className="kv-grid">
          <div className="kv-item">
            <span className="kv-label">required_evidence_count</span>
            <span className="kv-value mono">{direction.required_evidence_count}</span>
          </div>
          <div className="kv-item">
            <span className="kv-label">allow_self_attestation</span>
            <span className="kv-value mono">
              {direction.allow_self_attestation ? 'true' : 'false'}
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">max_void_depth</span>
            <span className="kv-value mono">{direction.max_void_depth}</span>
          </div>
          <div className="kv-item">
            <span className="kv-label">max_structural_parents</span>
            <span className="kv-value mono">{direction.max_structural_parents}</span>
          </div>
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
              <span className={`badge ${proposerCanEvidence ? '' : 'badge-tainted'}`}>
                {proposerCanEvidence ? 'Allowed' : 'Disallowed'}
              </span>
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">Acceptance quorum (k)</span>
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
                  creditSettlementMode === 'TIMER_WITH_CLAWBACK' ? 'badge-tainted' : ''
                }`}
              >
                {creditSettlementMode}
              </span>
            </span>
          </div>
          <div className="kv-item">
            <span className="kv-label">Blind review leases</span>
            <span className="kv-value">
              <span className={`badge ${blindReviewLeases ? 'badge-accent' : ''}`}>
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
        </div>
        <p className="field-hint" style={{ margin: '8px 0 0' }}>
          These fields are frozen at Direction creation and rejected by PATCH /config.
          Create a superseding Direction to change them.
        </p>
      </div>

      {validationError ? (
        <div className="banner banner-error" role="alert">
          <AlertCircle size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
          <div>{validationError}</div>
        </div>
      ) : null}

      {error ? (
        <div className="banner banner-error" role="alert">
          <AlertCircle size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
          <div>{error}</div>
        </div>
      ) : null}

      {savedNotice ? (
        <div className="banner banner-info">
          <CheckCircle2 size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
          <div>{savedNotice}</div>
        </div>
      ) : null}

      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <button
          type="submit"
          className="btn btn-primary"
          disabled={!isDirty || Boolean(validationError) || saving}
        >
          <Save size={15} strokeWidth={1.5} />
          <span>{saving ? 'Saving changes' : 'Save operational config'}</span>
        </button>
        <button
          type="button"
          className="btn"
          disabled={!isDirty || saving}
          onClick={() => {
            setForm(toFormState(direction));
            setError(null);
            setSavedNotice(null);
          }}
        >
          <RotateCcw size={15} strokeWidth={1.5} />
          <span>Reset</span>
        </button>
      </div>
    </form>
  );
}
