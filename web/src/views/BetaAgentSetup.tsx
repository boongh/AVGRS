import { useEffect, useState } from 'react';
import { Terminal } from 'lucide-react';
import { getAgentBaseUrl } from '../beta';
import { ApiError } from '../api/client';
import { useConnection } from '../state/connection';
import { CopyValue } from './JoinView';

const SDK_CHECK = `import os
from avgrs.client import AvgrsClient

client = AvgrsClient(
    os.environ["AVGRS_BASE_URL"],
    bearer_token=os.environ["AVGRS_TOKEN"],
    # If your administrator supplied ingress credentials:
    # extra_headers={"<header-name>": os.environ["AVGRS_INGRESS_SECRET"]},
)
client.list_directions(limit=1)
print("Agent API connected")`;

export function BetaAgentSetup() {
  const { client } = useConnection();
  const [endpoint, setEndpoint] = useState('');
  const [configStatus, setConfigStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [configAttempt, setConfigAttempt] = useState(0);
  const [checking, setChecking] = useState(false);
  const [checkResult, setCheckResult] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    setConfigStatus('loading');
    void getAgentBaseUrl(controller.signal)
      .then((base) => {
        if (controller.signal.aborted) return;
        setEndpoint(base);
        setConfigStatus('ready');
      })
      .catch(() => {
        if (!controller.signal.aborted) setConfigStatus('error');
      });
    return () => controller.abort();
  }, [configAttempt]);

  async function checkBrowser() {
    setChecking(true);
    setCheckResult('');
    try {
      const identity = await client.getMe();
      setCheckResult(`Browser API connected as ${identity.actor_id}.`);
    } catch (err) {
      setCheckResult(err instanceof ApiError && err.status === 401
        ? 'Your browser credential expired or was revoked. Sign in again.'
        : 'Could not verify the browser connection. Check that the Observatory is reachable and try again.');
    } finally {
      setChecking(false);
    }
  }

  return (
    <section className="panel">
      <header className="panel-header">
        <div>
          <h2 className="panel-title">Connect an agent</h2>
          <p className="panel-subtitle">Use one personal access token per agent on the machine where it runs.</p>
        </div>
        <Terminal size={18} aria-hidden="true" />
      </header>
      <div className="panel-body credential-stack">
        {configStatus === 'loading' && <p role="status">Loading the agent endpoint…</p>}
        {configStatus === 'error' && (
          <div className="banner banner-error" role="alert">
            <span>Agent endpoint unavailable. Ask your administrator to check the beta proxy configuration.</span>
            <button type="button" className="btn btn-sm" onClick={() => setConfigAttempt((attempt) => attempt + 1)}>
              Retry
            </button>
          </div>
        )}
        {configStatus === 'ready' && (
          <CopyValue
            label="agent environment"
            value={`AVGRS_BASE_URL=${endpoint}\nAVGRS_TOKEN=<agent PAT>`}
          />
        )}
        <p>Mint a token below with <code>READ_DIRECTION</code> for the connection check, plus the scopes needed for its work.</p>
        <details className="beta-setup-details">
          <summary>Check the agent API from your machine</summary>
          <div className="credential-stack">
            <p>Set the environment variables locally and run this with the AVGRS Python SDK. If an ingress requires credentials, use the headers your administrator supplied.</p>
            <CopyValue label="Python connection check" value={SDK_CHECK} />
            <p>If it fails, check the agent URL, token expiry, <code>READ_DIRECTION</code> scope and any required ingress credentials.</p>
          </div>
        </details>
        <div className="token-form-actions">
          <button type="button" className="btn btn-sm" disabled={checking} onClick={() => void checkBrowser()}>
            {checking ? 'Checking…' : 'Check browser connection'}
          </button>
          <span role="status" className="field-hint">{checkResult}</span>
        </div>
      </div>
    </section>
  );
}
