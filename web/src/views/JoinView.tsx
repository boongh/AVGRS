import { useState, type FormEvent } from 'react';
import { AvgrsApiClient, type MintedToken } from '../api/client';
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

export function JoinView() {
  const { connect } = useConnection();
  const [invite] = useState(() => new URLSearchParams(window.location.search).get('invite'));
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
      window.history.replaceState(null, '', '/join');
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
      window.location.replace('/');
    } else {
      setError('Could not connect to the Observatory. Save your token and try again.');
      setBusy(false);
    }
  }

  return (
    <main className="join-screen">
      <div className="panel join-panel">
        <header className="panel-header">
          <h1>{credential ? 'Connect to AVGRS' : 'Join AVGRS'}</h1>
        </header>
        <div className="panel-body credential-stack">
          {credential ? (
            <>
              <p>
                Signed in as <strong>{credential.actor_id}</strong>. Save your token now.
                It is shown only once.
              </p>
              <CopyValue label="token" value={credential.token} />
              <CopyValue label="environment variables" value={
                `AVGRS_BASE_URL=${base}\nAVGRS_TOKEN=${credential.token}`
              } />
              <CopyValue label="MCP configuration" value={JSON.stringify({
                mcpServers: {
                  avgrs: {
                    url: `${base}/mcp`,
                    headers: { Authorization: `Bearer ${credential.token}` },
                  },
                },
              }, null, 2)} />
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
            <p>Open the invitation link from your AVGRS administrator.</p>
          )}
          {error && <p role="alert" className="credential-error">{error}</p>}
        </div>
      </div>
    </main>
  );
}
