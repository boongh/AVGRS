import { useEffect, useState } from 'react';
import { AlertTriangle, RefreshCw } from 'lucide-react';
import type { AdminOverviewResponse } from '../api/types';
import { formatBytes } from '../components/graph/formatters';
import { extractErrorMessage, formatTimestamp } from '../components/ops/format';
import { useConnection } from '../state/connection';
import './onboarding.css';

const ACTION_LABELS: Record<string, string> = {
  create_invite: 'Create invitation',
  disable_user: 'Disable participant',
  revoke_invite: 'Revoke invitation',
  revoke_token: 'Revoke token',
};

export function BetaOverviewView() {
  const { client, isSystemAdmin, setActiveView } = useConnection();
  const [overview, setOverview] = useState<AdminOverviewResponse | null>(null);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!isSystemAdmin) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    void client.adminOverview(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setOverview(data);
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setError(extractErrorMessage(err));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [client, isSystemAdmin, revision]);

  if (!isSystemAdmin) return null;

  const metrics = overview && [
    { label: 'Participants', value: overview.total_users, detail: `${overview.active_users} active, ${overview.disabled_users} disabled` },
    { label: 'Active leases', value: overview.active_leases, detail: 'Work currently assigned' },
    { label: 'Pending invites', value: overview.pending_invites, detail: 'Available to redeem' },
    { label: 'Storage used', value: formatBytes(overview.storage_bytes), detail: 'Participant artifacts' },
  ];

  return (
    <div className="credential-stack beta-overview">
      <section className="panel beta-overview-summary" aria-labelledby="beta-summary-title">
        <header className="panel-header">
          <div>
            <h2 id="beta-summary-title" className="panel-title">Beta at a glance</h2>
            <p className="panel-subtitle">{overview ? `AVGRS server ${overview.server_version}` : 'Private beta instance'}</p>
          </div>
          <div className="token-form-actions">
            <button type="button" className="btn btn-sm" disabled={loading} onClick={() => setRevision((value) => value + 1)}>
              <RefreshCw size={14} aria-hidden="true" />
              {loading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="btn btn-sm btn-primary" onClick={() => setActiveView('tokens')}>
              Manage access
            </button>
          </div>
        </header>
        {error && <div className="banner banner-error beta-overview-message" role="alert">{error}</div>}
        {!overview && loading && <p className="panel-body" role="status">Loading beta overview…</p>}
        {metrics && (
          <dl className="beta-overview-metrics">
            {metrics.map(({ label, value, detail }) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd className="beta-metric-value tabular">{value}</dd>
                <dd className="beta-metric-detail">{detail}</dd>
              </div>
            ))}
          </dl>
        )}
      </section>

      {overview && (
        <>
          {overview.warnings.length > 0 && (
            <section className="banner banner-warn beta-overview-warnings" aria-labelledby="beta-warning-title">
              <AlertTriangle size={18} aria-hidden="true" />
              <div>
                <h2 id="beta-warning-title">Server warnings</h2>
                <ul>{overview.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
              </div>
            </section>
          )}
          <section className="panel" aria-labelledby="beta-audit-title">
            <header className="panel-header">
              <div>
                <h2 id="beta-audit-title" className="panel-title">Recent administrative actions</h2>
                <p className="panel-subtitle">The latest access and account changes recorded by the server.</p>
              </div>
            </header>
            {overview.recent_actions.length > 0 ? (
              <div className="table-wrap">
                <table className="data-table" aria-labelledby="beta-audit-title">
                  <thead>
                    <tr><th>Time</th><th>Administrator</th><th>Operation</th><th>Target</th><th>Result</th></tr>
                  </thead>
                  <tbody>
                    {overview.recent_actions.map((action, index) => (
                      <tr key={`${action.timestamp}-${index}`}>
                        <td className="mono">{formatTimestamp(action.timestamp)}</td>
                        <td>{action.actor_id}</td>
                        <td>{ACTION_LABELS[action.operation] ?? action.operation}</td>
                        <td className="mono beta-audit-target">{action.target}</td>
                        <td>
                          <span className={`badge ${action.result === 'success' ? 'badge-ok' : 'badge-danger'}`}>
                            {action.result === 'success' ? 'Success' : action.result}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="panel-body text-muted">No administrative actions recorded yet.</p>
            )}
          </section>
        </>
      )}
    </div>
  );
}
