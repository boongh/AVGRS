import { useState, useSyncExternalStore, type FormEvent } from 'react';
import { AvgrsApiClient, type MintedToken } from '../api/client';
import { currentInvite, forgetInvite, IS_BETA, subscribeInvite } from '../beta';
import { useConnection } from '../state/connection';
import './onboarding.css';

export function CopyValue({ label, value }: { label: string; value: string }) {
  const [status, setStatus] = useState('');

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setStatus('Copied');
    } catch {
      setStatus('Select and copy the text manually.');
    }
  }

  return (
    <div className="credential-value">
      <div className="credential-value-heading">
        <span className="field-label">{label}</span>
        <button type="button" className="btn btn-sm" onClick={() => void copy()}>
          Copy {label}
        </button>
      </div>
      <pre tabIndex={0}>{value}</pre>
      <span role="status" className="field-hint">{status}</span>
    </div>
  );
}

export function JoinView({ onJoined }: { onJoined: () => void }) {
  const { connect, setActiveView } = useConnection();
  const invite = useSyncExternalStore(subscribeInvite, currentInvite);
  const [username, setUsername] = useState('');
  const [credential, setCredential] = useState<MintedToken | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const base = window.location.origin;

  async function accept(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!invite || busy) return;
    setBusy(true);
    setError('');
    try {
      setCredential(await new AvgrsApiClient(base, '').acceptInvite(invite, username.trim()));
      forgetInvite();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not accept the invitation.');
    } finally {
      setBusy(false);
    }
  }

  async function launch() {
    if (!credential || busy) return;
    setBusy(true);
    setError('');
    if (await connect(base, credential.token)) {
      if (IS_BETA) {
        setCredential(null);
        setActiveView('tokens');
        onJoined();
      } else {
        window.location.replace('/');
      }
    } else {
      setError('Could not connect to the Observatory. Save your token and try again.');
      setBusy(false);
    }
  }

  return (
    <main className="join-screen">
      <div className="panel join-panel">
        <header className="panel-header">
          <h1>{credential ? (IS_BETA ? 'Save your browser credential' : 'Connect to AVGRS') : 'Join AVGRS'}</h1>
        </header>
        <div className="panel-body credential-stack">
          {credential ? (
            <>
              <p>
                Account created for <strong>{credential.actor_id}</strong>. This credential is shown once.
              </p>
              <CopyValue label={IS_BETA ? 'browser credential' : 'token'} value={credential.token} />
              {IS_BETA && (
                <p>Save it in a password manager. Open the Observatory to mint a separate, scoped token for each agent.</p>
              )}
              {!IS_BETA && <CopyValue label="environment variables" value={
                `AVGRS_BASE_URL=${base}\nAVGRS_TOKEN=${credential.token}`
              } />}
              {!IS_BETA && <CopyValue label="MCP configuration" value={JSON.stringify({
                mcpServers: {
                  avgrs: {
                    url: `${base}/mcp`,
                    headers: { Authorization: `Bearer ${credential.token}` },
                  },
                },
              }, null, 2)} />}
              <button type="button" className="btn btn-primary" onClick={() => void launch()} disabled={busy}>
                Open Observatory
              </button>
            </>
          ) : invite ? (
            <form onSubmit={(event) => void accept(event)} className="credential-stack">
              <label className="field">
                <span className="field-label">Username</span>
                <input className="input" autoComplete="username" required maxLength={100}
                  value={username} onChange={(event) => setUsername(event.target.value)} />
              </label>
              <button type="submit" className="btn btn-primary" disabled={busy || !username.trim()}>
                Accept invitation
              </button>
            </form>
          ) : (
            <p>{IS_BETA
              ? 'Open the original invitation link from your AVGRS administrator. If it has expired, ask for a new one.'
              : 'Open the invitation link from your AVGRS administrator.'}</p>
          )}
          {error && <p role="alert" className="credential-error">{error}</p>}
        </div>
      </div>
    </main>
  );
}
