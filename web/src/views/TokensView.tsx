import { useEffect, useState, type FormEvent } from 'react';
import { ApiError, type PersonalToken } from '../api/client';
import { useConnection } from '../state/connection';
import { CopyValue } from './JoinView';
import './onboarding.css';

const MEMBER_ROLES = ['CONTRIBUTOR', 'AUDITOR', 'EVIDENCER', 'REVIEWER'];

function dateLabel(timestamp: number | null): string {
  return timestamp === null ? '—' : new Date(timestamp * 1000).toLocaleString();
}

export function TokensView() {
  const { client, isAuthenticated, isSystemAdmin, effectiveNow, setAuthModalOpen, disconnect } =
    useConnection();
  const [tokens, setTokens] = useState<PersonalToken[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [label, setLabel] = useState('');
  const [inviteLabel, setInviteLabel] = useState('');
  const [secret, setSecret] = useState('');
  const [inviteLink, setInviteLink] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    setTokens([]);
    setLoaded(false);
    setUnavailable(false);
    setSecret('');
    setInviteLink('');
    setError('');
    if (!isAuthenticated) return;
    const abort = new AbortController();
    void client.listTokens(abort.signal).then((page) => {
      setTokens(page.items);
      setLoaded(true);
    }).catch((err: unknown) => {
      if (abort.signal.aborted) return;
      if (err instanceof ApiError && err.status === 404) setUnavailable(true);
      else setError(err instanceof Error ? err.message : 'Could not load tokens.');
    });
    return () => abort.abort();
  }, [client, isAuthenticated]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not complete the request.');
    } finally {
      setBusy(false);
    }
  }

  function mint(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void run(async () => {
      const issued = await client.mintToken(label.trim());
      setSecret(issued.token);
      setLabel('');
      setTokens((await client.listTokens()).items);
    });
  }

  function generateInvite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void run(async () => {
      const { invite_code } = await client.createInvite(inviteLabel.trim(), MEMBER_ROLES, 86400);
      const url = new URL('/join', client.baseUrl);
      url.searchParams.set('invite', invite_code);
      setInviteLink(url.toString());
      setInviteLabel('');
    });
  }

  function revoke(token: PersonalToken) {
    if (!window.confirm(`Revoke “${token.label}”? Any agents using it will lose access.`)) return;
    void run(async () => {
      await client.revokeToken(token.token_id);
      try {
        setTokens((await client.listTokens()).items);
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) disconnect();
        else throw err;
      }
    });
  }

  if (!isAuthenticated) {
    return <div className="panel panel-body">
      <button type="button" className="btn btn-primary" onClick={() => setAuthModalOpen(true)}>
        Connect to manage tokens
      </button>
    </div>;
  }
  if (unavailable) {
    return <p className="panel panel-body">Token management is unavailable on this server.</p>;
  }

  return (
    <div className="credential-stack">
      {error && <p role="alert" className="credential-error">{error}</p>}
      <section className="panel">
        <header className="panel-header"><h2 className="panel-title">Personal access tokens</h2></header>
        <div className="panel-body credential-stack">
          {loaded && <form className="credential-form" onSubmit={mint}>
            <label className="field">
              <span className="field-label">Token label</span>
              <input className="input" value={label} maxLength={200}
                onChange={(event) => setLabel(event.target.value)} required />
            </label>
            <button type="submit" className="btn btn-primary" disabled={busy || !label.trim()}>
              Mint token
            </button>
          </form>}
          {secret && <div className="credential-issued">
            <p>Save this token now. It is shown only once.</p>
            <CopyValue label="token" value={secret} />
            <button type="button" className="btn btn-sm" onClick={() => setSecret('')}>Hide token</button>
          </div>}
          {tokens.length > 0 ? (
            <div className="table-wrap">
              <table className="data-table">
                <thead><tr><th>Label</th><th>Last used</th><th>Expires</th><th>Status</th><th>Action</th></tr></thead>
                <tbody>
                  {tokens.map((entry) => {
                    const revoked = entry.revoked_at !== null;
                    const expired = entry.expires_at !== null && entry.expires_at <= effectiveNow();
                    return <tr key={entry.token_id}>
                      <td>{entry.label}</td>
                      <td>{dateLabel(entry.last_used_at)}</td>
                      <td>{dateLabel(entry.expires_at)}</td>
                      <td>{revoked ? 'Revoked' : expired ? 'Expired' : 'Active'}</td>
                      <td>{!revoked && !expired && <button type="button" className="btn btn-sm"
                        disabled={busy} aria-label={`Revoke ${entry.label}`} onClick={() => revoke(entry)}>
                        Revoke
                      </button>}</td>
                    </tr>;
                  })}
                </tbody>
              </table>
            </div>
          ) : loaded ? <p>No personal access tokens yet.</p> : null}
        </div>
      </section>
      {isSystemAdmin && loaded && <section className="panel">
        <header className="panel-header"><h2 className="panel-title">Invite a researcher</h2></header>
        <div className="panel-body credential-stack">
          <p>The link can be used once and expires after 24 hours.</p>
          <form className="credential-form" onSubmit={generateInvite}>
            <label className="field">
              <span className="field-label">Invitation label</span>
              <input className="input" value={inviteLabel} maxLength={200}
                onChange={(event) => setInviteLabel(event.target.value)} required />
            </label>
            <button type="submit" className="btn btn-primary" disabled={busy || !inviteLabel.trim()}>
              Generate invitation
            </button>
          </form>
          {inviteLink && <CopyValue label="invitation link" value={inviteLink} />}
        </div>
      </section>}
    </div>
  );
}
