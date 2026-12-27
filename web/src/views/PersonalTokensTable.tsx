import type { PersonalToken } from '../api/client';
import { IS_BETA } from '../beta';
import { formatTimestamp } from '../components/ops/format';

interface PersonalTokensTableProps {
  tokens: PersonalToken[];
  liveNow: number;
  busy: boolean;
  tableLabel: string;
  onRevoke: (token: PersonalToken) => void;
}

export function PersonalTokensTable({ tokens, liveNow, busy, tableLabel, onRevoke }: PersonalTokensTableProps) {
  return (
    <div className="table-wrap">
      <table className="data-table" aria-label={tableLabel}>
        <thead>
          <tr>
            <th>Label</th>
            <th>Scopes</th>
            <th>Created</th>
            <th>Last used</th>
            <th>Expires</th>
            <th>Status</th>
            <th>Action</th>
          </tr>
        </thead>
        <tbody>
          {tokens.map((entry) => {
            const revoked = entry.revoked_at !== null;
            const protectedToken = IS_BETA && entry.token_id === 'bootstrap';
            const expired =
              entry.expires_at !== null && entry.expires_at <= liveNow;
            return (
              <tr key={entry.token_id}>
                <td>{entry.label}</td>
                <td>
                  {entry.scopes === null ? (
                    <span className="badge badge-accent">
                      Full access
                    </span>
                  ) : entry.scopes.length > 0 ? (
                    <div className="token-pill-wrap">
                      {entry.scopes.map((scope) => (
                        <span
                          key={scope}
                          className="token-scope-pill"
                        >
                          {scope}
                        </span>
                      ))}
                    </div>
                  ) : (
                    <span className="text-muted">None</span>
                  )}
                </td>
                <td className="mono">
                  {formatTimestamp(entry.created_at)}
                </td>
                <td className="mono">
                  {formatTimestamp(entry.last_used_at)}
                </td>
                <td className="mono">
                  {entry.expires_at === null ? (
                    <span className="text-muted">Never</span>
                  ) : (
                    formatTimestamp(entry.expires_at)
                  )}
                </td>
                <td>
                  {revoked ? (
                    <span
                      className="badge badge-danger"
                      title={`Revoked at ${formatTimestamp(entry.revoked_at)}`}
                    >
                      Revoked
                    </span>
                  ) : expired ? (
                    <span className="badge">Expired</span>
                  ) : (
                    <span className="badge badge-ok">Active</span>
                  )}
                </td>
                <td>
                  {protectedToken ? (
                    <span className="text-muted">Protected</span>
                  ) : !revoked && !expired ? (
                    <button
                      type="button"
                      className="btn btn-xs btn-danger"
                      disabled={busy}
                      aria-label={`Revoke ${entry.label}`}
                      onClick={() => onRevoke(entry)}
                    >
                      Revoke
                    </button>
                  ) : (
                    <span className="text-muted">—</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
