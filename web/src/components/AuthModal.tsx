import { useEffect, useState, type FormEvent } from 'react';
import { KeyRound, Server, ShieldAlert, X } from 'lucide-react';
import { IS_BETA } from '../beta';
import {
  DEV_TOKEN_PRESETS,
  isLoopbackUrl,
  useConnection,
} from '../state/connection';

export function AuthModal() {
  const {
    baseUrl,
    token,
    health,
    me,
    isConnecting,
    connectionError,
    authModalOpen,
    setAuthModalOpen,
    connect,
    disconnect,
  } = useConnection();

  const [draftUrl, setDraftUrl] = useState<string>(baseUrl);
  const [draftToken, setDraftToken] = useState<string>(token);

  useEffect(() => {
    if (authModalOpen) {
      setDraftUrl(baseUrl);
      setDraftToken(IS_BETA ? '' : token);
    }
  }, [authModalOpen, baseUrl, token]);

  if (!authModalOpen) {
    return null;
  }

  const showDevPresets = !IS_BETA && isLoopbackUrl(draftUrl);

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    void connect(draftUrl, draftToken);
    if (IS_BETA) setDraftToken('');
  };

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="auth-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget && health) {
          setAuthModalOpen(false);
        }
      }}
    >
      <div className="modal-card">
        <div className="panel-header">
          <div>
            <h2 id="auth-modal-title" className="panel-title">
              {IS_BETA ? 'Sign in to the Observatory' : 'Server connection'}
            </h2>
            <p className="panel-subtitle">
              {IS_BETA
                ? 'Use your browser credential. This tab keeps it for up to 8 hours.'
                : 'Credentials are kept in sessionStorage and sent via Authorization header'}
            </p>
          </div>
          {health ? (
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              aria-label="Close connection dialog"
              onClick={() => setAuthModalOpen(false)}
            >
              <X size={16} strokeWidth={1.5} />
            </button>
          ) : null}
        </div>

        <form className="panel-body" onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {connectionError ? (
            <div className="banner banner-error" role="alert">
              <ShieldAlert size={16} strokeWidth={1.5} style={{ flexShrink: 0, marginTop: 2 }} />
              <div>{connectionError}</div>
            </div>
          ) : null}

          {!IS_BETA && <div className="field">
            <label htmlFor="avgrs-base-url" className="field-label">
              Server base URL
            </label>
            <input
              id="avgrs-base-url"
              type="url"
              className="input mono"
              value={draftUrl}
              onChange={(e) => setDraftUrl(e.target.value)}
              placeholder="http://127.0.0.1:8000"
              required
            />
            <span className="field-hint">
              Start locally with <code className="mono">--cors-origins http://127.0.0.1:5173</code>
            </span>
          </div>}

          <div className="field">
            <label htmlFor="avgrs-bearer-token" className="field-label">
              {IS_BETA ? 'Browser credential' : 'Bearer token'}
            </label>
            <input
              id="avgrs-bearer-token"
              type="password"
              className="input mono"
              value={draftToken}
              onChange={(e) => setDraftToken(e.target.value)}
              placeholder={IS_BETA ? undefined : 'avgrs-admin-token'}
              autoComplete="off"
              required={IS_BETA}
            />
            <span className="field-hint">
              {IS_BETA
                ? 'Use the credential issued when you joined or one provided by the owner.'
                : 'Required for observability endpoints, live SSE, and role-gated actions'}
            </span>
          </div>

          {showDevPresets ? (
            <div className="field">
              <span className="field-label">Loopback conformance presets</span>
              <div className="preset-grid">
                {DEV_TOKEN_PRESETS.map((preset) => (
                  <button
                    key={preset.token}
                    type="button"
                    className="preset-btn"
                    onClick={() => setDraftToken(preset.token)}
                  >
                    <span className="preset-btn-title">{preset.label}</span>
                    <span className="preset-btn-sub mono">{preset.roleHint}</span>
                  </button>
                ))}
              </div>
            </div>
          ) : null}

          {health ? (
            <div className="kv-grid" style={{ paddingTop: 8, borderTop: '1px solid var(--border-subtle)' }}>
              <div className="kv-item">
                <span className="kv-label">Protocol / schema</span>
                <span className="kv-value mono">
                  v{health.protocol_version} / v{health.schema_version}
                </span>
              </div>
              <div className="kv-item">
                <span className="kv-label">Authenticated actor</span>
                <span className="kv-value mono">{me ? me.actor_id : 'Anonymous'}</span>
              </div>
            </div>
          ) : null}

          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, paddingTop: 8 }}>
            {me ? (
              <button type="button" className="btn btn-ghost" onClick={disconnect}>
                {IS_BETA ? 'Sign out' : 'Clear token'}
              </button>
            ) : (
              <span className="text-muted" style={{ fontSize: 12, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Server size={14} strokeWidth={1.5} />
                {IS_BETA ? baseUrl : 'Zero direct DB access'}
              </span>
            )}

            <div style={{ display: 'flex', gap: 8 }}>
              {health ? (
                <button
                  type="button"
                  className="btn"
                  onClick={() => setAuthModalOpen(false)}
                >
                  Cancel
                </button>
              ) : null}
              <button type="submit" className="btn btn-primary" disabled={isConnecting}>
                <KeyRound size={15} strokeWidth={1.5} />
                {IS_BETA ? (isConnecting ? 'Signing in' : 'Sign in') : (isConnecting ? 'Connecting' : 'Connect')}
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}
