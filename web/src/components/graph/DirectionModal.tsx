import { useEffect, useMemo, useState } from 'react';
import { AlertCircle, CheckCircle2, FileCode2, X } from 'lucide-react';
import { ApiError } from '../../api/client';
import type { DirectionResponse } from '../../api/types';
import { useConnection } from '../../state/connection';
import {
  DIRECTION_TEMPLATES,
  type DirectionTemplate,
  validateCreateDirectionPayload,
} from './directionTemplates';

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
    setSubmitError(null);
  };

  // Convenience sync helpers for top-level identity fields when JSON is currently parseable
  const updateField = (key: 'direction_id' | 'title' | 'description', value: string) => {
    try {
      const obj = JSON.parse(rawJson) as Record<string, unknown>;
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
        obj[key] = value;
        setRawJson(JSON.stringify(obj, null, 2));
      }
    } catch {
      // Ignore quick-field update when raw JSON has syntax errors
    }
  };

  let quickDirectionId = '';
  let quickTitle = '';
  let quickRunner = '';
  let jsonParseable = false;
  try {
    const obj = JSON.parse(rawJson) as Record<string, unknown>;
    if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
      jsonParseable = true;
      quickDirectionId = typeof obj.direction_id === 'string' ? obj.direction_id : '';
      quickTitle = typeof obj.title === 'string' ? obj.title : '';
      const ep = obj.execution_profile as Record<string, unknown> | undefined;
      quickRunner = ep && typeof ep.runner_type === 'string' ? ep.runner_type : '';
    }
  } catch {
    jsonParseable = false;
  }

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
                onChange={(e) => setRawJson(e.target.value)}
              />
              <span className="field-hint">
                Immutable fields (schemas, rubric, execution profile, indexed metrics,
                required_evidence_count, allow_self_attestation) are locked upon creation.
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
