import { useEffect, useMemo, useState } from 'react';
import { AlertCircle, CheckCircle2, FileCode2, ShieldCheck, X } from 'lucide-react';
import { ApiError } from '../../api/client';
import type { DirectionResponse } from '../../api/types';
import { useConnection } from '../../state/connection';
import {
  ADVERSARIAL_HARDENING_POLICY,
  CREDIT_SETTLEMENT_MODES,
  DEFAULT_HARDENING_POLICY,
  DIRECTION_TEMPLATES,
  ROLE_SEPARATION_MODES,
  type CreditSettlementMode,
  type DirectionTemplate,
  type HardeningPolicyValues,
  type RoleSeparationMode,
  validateCreateDirectionPayload,
} from './directionTemplates';

function parsePointersInput(input: string): string[] {
  return input
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

function formatPointersInput(pointers: unknown): string {
  if (!Array.isArray(pointers)) return '';
  return pointers.filter((v): v is string => typeof v === 'string').join(', ');
}

export interface DirectionModalProps {
  open: boolean;
  onClose: () => void;
  onCreated: (direction: DirectionResponse) => void;
}

export function DirectionModal({ open, onClose, onCreated }: DirectionModalProps) {
  const { client } = useConnection();
  const [selectedTemplateId, setSelectedTemplateId] =
    useState<DirectionTemplate['id']>('continual-learning');
  const [rawJson, setRawJson] = useState<string>(() => {
    const initial = DIRECTION_TEMPLATES[0];
    return initial ? JSON.stringify(initial.payload, null, 2) : '{}';
  });
  const [pointersDraft, setPointersDraft] = useState<string>(() => {
    const initial = DIRECTION_TEMPLATES[0];
    return formatPointersInput(initial?.payload.blind_redacted_pointers);
  });
  const [unsealDelayDraft, setUnsealDelayDraft] = useState<string>(() => {
    const initial = DIRECTION_TEMPLATES[0];
    return String(initial?.payload.rejected_unseal_delay_sec ?? 0);
  });
  const [proposerEvidenceTouched, setProposerEvidenceTouched] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) {
        onClose();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose, submitting]);

  const validation = useMemo(() => validateCreateDirectionPayload(rawJson), [rawJson]);

  if (!open) return null;

  const applyTemplate = (template: DirectionTemplate) => {
    setSelectedTemplateId(template.id);
    setRawJson(JSON.stringify(template.payload, null, 2));
    setPointersDraft(formatPointersInput(template.payload.blind_redacted_pointers));
    setUnsealDelayDraft(String(template.payload.rejected_unseal_delay_sec ?? 0));
    setProposerEvidenceTouched(false);
    setSubmitError(null);
  };

  // Convenience sync helpers for top-level fields when JSON is currently parseable
  const updateJsonObject = (mutator: (obj: Record<string, unknown>) => void) => {
    try {
      const obj = JSON.parse(rawJson) as Record<string, unknown>;
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
        mutator(obj);
        setRawJson(JSON.stringify(obj, null, 2));
      }
    } catch {
      // Ignore quick-field update when raw JSON has syntax errors
    }
  };

  const updateField = (key: 'direction_id' | 'title' | 'description', value: string) => {
    updateJsonObject((obj) => {
      obj[key] = value;
    });
  };

  const applyHardeningProfile = (profile: HardeningPolicyValues) => {
    updateJsonObject((obj) => {
      const existingPointers = Array.isArray(obj.blind_redacted_pointers)
        ? obj.blind_redacted_pointers.filter((v): v is string => typeof v === 'string')
        : [];
      const nextPointers =
        profile.blind_review_leases && existingPointers.length > 0
          ? existingPointers
          : [...profile.blind_redacted_pointers];
      obj.role_separation_mode = profile.role_separation_mode;
      obj.proposer_can_evidence = profile.proposer_can_evidence;
      obj.required_acceptance_count = profile.required_acceptance_count;
      obj.credit_settlement_mode = profile.credit_settlement_mode;
      obj.blind_review_leases = profile.blind_review_leases;
      obj.rejected_unseal_delay_sec = profile.rejected_unseal_delay_sec;
      obj.blind_redacted_pointers = nextPointers;
      setPointersDraft(nextPointers.join(', '));
      setUnsealDelayDraft(String(profile.rejected_unseal_delay_sec));
    });
    setProposerEvidenceTouched(false);
  };

  const handleRawJsonChange = (nextRaw: string) => {
    setRawJson(nextRaw);
    try {
      const obj = JSON.parse(nextRaw) as Record<string, unknown>;
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
        if (Array.isArray(obj.blind_redacted_pointers)) {
          setPointersDraft(formatPointersInput(obj.blind_redacted_pointers));
        } else if (obj.blind_redacted_pointers === undefined) {
          setPointersDraft('');
        }
        if (typeof obj.rejected_unseal_delay_sec === 'number') {
          setUnsealDelayDraft(String(obj.rejected_unseal_delay_sec));
        } else if (obj.rejected_unseal_delay_sec === undefined) {
          setUnsealDelayDraft('0');
        }
      }
    } catch {
      // Wait until JSON is valid again before re-syncing text drafts
    }
  };

  let quickDirectionId = '';
  let quickTitle = '';
  let quickRunner = '';
  let quickRoleSeparation: RoleSeparationMode = 'NONE';
  let quickProposerCanEvidence = true;
  let quickRequiredAcceptanceCount: 1 | 2 = 1;
  let quickCreditSettlement: CreditSettlementMode = 'ON_TERMINAL';
  let quickBlindReviewLeases = false;
  let quickUnsealDelay = 0;
  let jsonParseable = false;
  try {
    const obj = JSON.parse(rawJson) as Record<string, unknown>;
    if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
      jsonParseable = true;
      quickDirectionId = typeof obj.direction_id === 'string' ? obj.direction_id : '';
      quickTitle = typeof obj.title === 'string' ? obj.title : '';
      const ep = obj.execution_profile as Record<string, unknown> | undefined;
      quickRunner = ep && typeof ep.runner_type === 'string' ? ep.runner_type : '';
      if (
        typeof obj.role_separation_mode === 'string' &&
        (ROLE_SEPARATION_MODES as readonly string[]).includes(obj.role_separation_mode)
      ) {
        quickRoleSeparation = obj.role_separation_mode as RoleSeparationMode;
      }
      if (typeof obj.proposer_can_evidence === 'boolean') {
        quickProposerCanEvidence = obj.proposer_can_evidence;
      }
      if (obj.required_acceptance_count === 1 || obj.required_acceptance_count === 2) {
        quickRequiredAcceptanceCount = obj.required_acceptance_count;
      }
      if (
        typeof obj.credit_settlement_mode === 'string' &&
        (CREDIT_SETTLEMENT_MODES as readonly string[]).includes(obj.credit_settlement_mode)
      ) {
        quickCreditSettlement = obj.credit_settlement_mode as CreditSettlementMode;
      }
      if (typeof obj.blind_review_leases === 'boolean') {
        quickBlindReviewLeases = obj.blind_review_leases;
      }
      if (
        typeof obj.rejected_unseal_delay_sec === 'number' &&
        Number.isFinite(obj.rejected_unseal_delay_sec)
      ) {
        quickUnsealDelay = obj.rejected_unseal_delay_sec;
      }
    }
  } catch {
    jsonParseable = false;
  }

  const isAdversarialProfile =
    quickRoleSeparation === 'STRICT_NODE' &&
    !quickProposerCanEvidence &&
    quickRequiredAcceptanceCount === 2 &&
    quickCreditSettlement === 'TIMER_WITH_CLAWBACK' &&
    quickBlindReviewLeases &&
    quickUnsealDelay > 0;

  const isStandardProfile =
    quickRoleSeparation === 'NONE' &&
    quickProposerCanEvidence &&
    quickRequiredAcceptanceCount === 1 &&
    quickCreditSettlement === 'ON_TERMINAL' &&
    !quickBlindReviewLeases &&
    quickUnsealDelay === 0;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!validation.valid || !validation.parsed) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const created = await client.createDirection(validation.parsed);
      onCreated(created);
      onClose();
    } catch (err) {
      if (err instanceof ApiError) {
        setSubmitError(`${err.code}: ${err.message}`);
      } else if (err instanceof Error) {
        setSubmitError(err.message);
      } else {
        setSubmitError('Failed to create direction');
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="create-direction-title"
      onClick={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose();
      }}
    >
      <div className="modal-card modal-card-wide">
        <div className="panel-header">
          <div>
            <h2 id="create-direction-title" className="panel-title">
              Create research direction
            </h2>
            <p className="panel-subtitle">
              Define an immutable contract and initial operational parameters
            </p>
          </div>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={onClose}
            disabled={submitting}
            aria-label="Close modal"
          >
            <X size={16} strokeWidth={1.5} />
          </button>
        </div>

        <form onSubmit={handleSubmit}>
          <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <div className="field">
              <span className="field-label">Starter template</span>
              <div className="preset-grid">
                {DIRECTION_TEMPLATES.map((tpl) => {
                  const active = selectedTemplateId === tpl.id;
                  return (
                    <button
                      key={tpl.id}
                      type="button"
                      className="preset-btn"
                      style={
                        active
                          ? {
                              borderColor: 'var(--accent)',
                              background: 'var(--bg-active)',
                            }
                          : undefined
                      }
                      onClick={() => applyTemplate(tpl)}
                    >
                      <span className="preset-btn-title">{tpl.name}</span>
                      <span className="preset-btn-sub mono truncate" style={{ maxWidth: '100%' }}>
                        {tpl.subtitle}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>

            {jsonParseable ? (
              <>
                <div className="config-grid">
                  <label className="field">
                    <span className="field-label">Direction ID (optional)</span>
                    <input
                      className="input mono"
                      type="text"
                      value={quickDirectionId}
                      placeholder="auto-generated if blank"
                      onChange={(e) => updateField('direction_id', e.target.value)}
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">Title</span>
                    <input
                      className="input"
                      type="text"
                      value={quickTitle}
                      placeholder="Research direction title"
                      onChange={(e) => updateField('title', e.target.value)}
                    />
                  </label>
                  <div className="field">
                    <span className="field-label">Runner type</span>
                    <div
                      className="input mono text-secondary truncate"
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        background: 'var(--bg-elevated)',
                      }}
                      title={quickRunner}
                    >
                      {quickRunner || '—'}
                    </div>
                  </div>
                </div>

                <div className="immutable-policy-box" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      flexWrap: 'wrap',
                      gap: 8,
                    }}
                  >
                    <span
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 6,
                        fontSize: 13,
                        fontWeight: 600,
                      }}
                    >
                      <ShieldCheck size={14} strokeWidth={1.5} className="text-muted" />
                      <span>Hardening and governance policy (immutable)</span>
                    </span>
                    <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                      <button
                        type="button"
                        className={`btn btn-xs ${isStandardProfile ? 'btn-primary' : ''}`}
                        onClick={() => applyHardeningProfile(DEFAULT_HARDENING_POLICY)}
                      >
                        Standard
                      </button>
                      <button
                        type="button"
                        className={`btn btn-xs ${isAdversarialProfile ? 'btn-primary' : ''}`}
                        onClick={() => applyHardeningProfile(ADVERSARIAL_HARDENING_POLICY)}
                      >
                        Adversarial / Hardened
                      </button>
                    </div>
                  </div>

                  <div className="config-grid">
                    <label className="field">
                      <span className="field-label">Role separation mode</span>
                      <select
                        className="select mono"
                        value={quickRoleSeparation}
                        onChange={(e) => {
                          const nextMode = e.target.value as RoleSeparationMode;
                          updateJsonObject((obj) => {
                            obj.role_separation_mode = nextMode;
                            if (!proposerEvidenceTouched) {
                              obj.proposer_can_evidence = nextMode === 'NONE';
                            }
                          });
                        }}
                      >
                        <option value="NONE">NONE</option>
                        <option value="DOER_CHECKER">DOER_CHECKER</option>
                        <option value="STRICT_NODE">STRICT_NODE</option>
                      </select>
                    </label>

                    <label className="field">
                      <span className="field-label">Acceptance quorum</span>
                      <select
                        className="select"
                        value={String(quickRequiredAcceptanceCount)}
                        onChange={(e) => {
                          const nextCount = Number(e.target.value) === 2 ? 2 : 1;
                          updateJsonObject((obj) => {
                            obj.required_acceptance_count = nextCount;
                          });
                        }}
                      >
                        <option value="1">1 (Single reviewer)</option>
                        <option value="2">2 (Dual-reviewer quorum)</option>
                      </select>
                    </label>

                    <label className="field">
                      <span className="field-label">Credit settlement mode</span>
                      <select
                        className="select mono"
                        value={quickCreditSettlement}
                        onChange={(e) => {
                          const nextSettlement = e.target.value as CreditSettlementMode;
                          updateJsonObject((obj) => {
                            obj.credit_settlement_mode = nextSettlement;
                          });
                        }}
                      >
                        <option value="ON_TERMINAL">ON_TERMINAL</option>
                        <option value="TIMER_WITH_CLAWBACK">TIMER_WITH_CLAWBACK</option>
                      </select>
                    </label>

                    <label className="field">
                      <span className="field-label">Rejected unseal delay (sec)</span>
                      <input
                        className="input mono"
                        type="number"
                        min={0}
                        step="any"
                        value={unsealDelayDraft}
                        onChange={(e) => {
                          const rawVal = e.target.value;
                          setUnsealDelayDraft(rawVal);
                          if (rawVal.trim() === '') {
                            updateJsonObject((obj) => {
                              obj.rejected_unseal_delay_sec = 0;
                            });
                            return;
                          }
                          const parsed = Number(rawVal);
                          if (Number.isFinite(parsed)) {
                            updateJsonObject((obj) => {
                              obj.rejected_unseal_delay_sec = parsed;
                            });
                          }
                        }}
                      />
                    </label>
                  </div>

                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      flexWrap: 'wrap',
                      gap: 16,
                    }}
                  >
                    <label
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 8,
                        fontSize: 13,
                        cursor: 'pointer',
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={quickBlindReviewLeases}
                        onChange={(e) => {
                          const checked = e.target.checked;
                          updateJsonObject((obj) => {
                            obj.blind_review_leases = checked;
                          });
                        }}
                      />
                      <span>Blind review leases</span>
                    </label>

                    <label
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 8,
                        fontSize: 13,
                        cursor: 'pointer',
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={quickProposerCanEvidence}
                        onChange={(e) => {
                          const checked = e.target.checked;
                          setProposerEvidenceTouched(true);
                          updateJsonObject((obj) => {
                            obj.proposer_can_evidence = checked;
                          });
                        }}
                      />
                      <span>Proposer can evidence</span>
                    </label>
                  </div>

                  <label className="field">
                    <span className="field-label">
                      Blind redacted pointers (comma- or newline-separated RFC 6901 pointers)
                    </span>
                    <input
                      className="input mono"
                      type="text"
                      placeholder="/author, /notes"
                      value={pointersDraft}
                      onChange={(e) => {
                        const nextDraft = e.target.value;
                        setPointersDraft(nextDraft);
                        const pointers = parsePointersInput(nextDraft);
                        updateJsonObject((obj) => {
                          obj.blind_redacted_pointers = pointers;
                        });
                      }}
                    />
                  </label>
                </div>
              </>
            ) : null}

            <div className="field">
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                }}
              >
                <label
                  htmlFor="direction-json-editor"
                  className="field-label"
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
                >
                  <FileCode2 size={14} strokeWidth={1.5} />
                  <span>Direction contract payload (JSON)</span>
                </label>
                <span
                  className={`badge ${validation.valid ? 'badge-ok' : 'badge-danger'}`}
                  style={{ gap: 4 }}
                >
                  {validation.valid ? (
                    <>
                      <CheckCircle2 size={12} strokeWidth={1.75} />
                      <span>Valid contract</span>
                    </>
                  ) : (
                    <>
                      <AlertCircle size={12} strokeWidth={1.75} />
                      <span>
                        {validation.errors.length} validation{' '}
                        {validation.errors.length === 1 ? 'issue' : 'issues'}
                      </span>
                    </>
                  )}
                </span>
              </div>
              <textarea
                id="direction-json-editor"
                className="textarea mono"
                style={{ minHeight: 280, fontSize: 12 }}
                spellCheck={false}
                value={rawJson}
                onChange={(e) => handleRawJsonChange(e.target.value)}
              />
              <span className="field-hint">
                Immutable fields (schemas, rubric, execution profile, indexed metrics,
                required_evidence_count, allow_self_attestation, and hardening policy)
                are locked upon creation.
              </span>
            </div>

            {!validation.valid ? (
              <div className="banner banner-error" role="alert">
                <AlertCircle size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
                <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {validation.errors.slice(0, 5).map((errMsg, idx) => (
                    <div key={idx}>{errMsg}</div>
                  ))}
                  {validation.errors.length > 5 ? (
                    <div className="text-muted">
                      And {validation.errors.length - 5} more issues
                    </div>
                  ) : null}
                </div>
              </div>
            ) : null}

            {submitError ? (
              <div className="banner banner-error" role="alert">
                <AlertCircle size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
                <div>{submitError}</div>
              </div>
            ) : null}
          </div>

          <div className="modal-footer">
            <button
              type="button"
              className="btn"
              onClick={onClose}
              disabled={submitting}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="btn btn-primary"
              disabled={!validation.valid || submitting}
            >
              {submitting ? 'Creating direction' : 'Create direction'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
