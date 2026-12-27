import { useEffect, useState } from 'react';
import type { PersonalToken } from '../api/client';
import { extractErrorMessage } from '../components/ops/format';
import { useConnection } from '../state/connection';
import { PersonalTokensTable } from './PersonalTokensTable';

export function ParticipantTokens({ actorId, liveNow, onRevoked }: {
  actorId: string;
  liveNow: number;
  onRevoked: () => void;
}) {
  const { client } = useConnection();
  const [tokens, setTokens] = useState<PersonalToken[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    void client.adminListUserTokens(actorId, controller.signal)
      .then(({ items }) => {
        if (!controller.signal.aborted) setTokens(items);
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setError(extractErrorMessage(err));
      });
    return () => controller.abort();
  }, [actorId, client]);

  async function revoke(token: PersonalToken) {
    if (busy || !window.confirm(`Revoke “${token.label}” for ${actorId}? Clients using this token will lose access.`)) return;
    setBusy(true);
    setError('');
    setStatus('');
    try {
      await client.adminRevokeUserToken(actorId, token.token_id);
      setTokens((current) => current?.map((item) => item.token_id === token.token_id
        ? { ...item, revoked_at: Date.now() / 1000 }
        : item) ?? null);
      setStatus(`Revoked “${token.label}”.`);
      onRevoked();
      const { items } = await client.adminListUserTokens(actorId);
      setTokens(items);
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="credential-stack beta-participant-tokens" aria-label={`Tokens for ${actorId}`}>
      <h3>Tokens for <span className="mono">{actorId}</span></h3>
      {error && <p role="alert" className="credential-error">{error}</p>}
      {status && <p role="status">{status}</p>}
      {tokens === null ? (
        !error && <p role="status">Loading tokens…</p>
      ) : tokens.length === 0 ? (
        <p>No tokens issued.</p>
      ) : (
        <PersonalTokensTable tokens={tokens} liveNow={liveNow} busy={busy}
          tableLabel={`Personal access tokens for ${actorId}`} onRevoke={(token) => void revoke(token)} />
      )}
    </section>
  );
}
