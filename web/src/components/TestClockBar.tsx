import { useEffect, useState, type FormEvent } from 'react';
import {
  ChevronDown,
  ChevronUp,
  Clock,
  FastForward,
  RefreshCw,
  Wrench,
} from 'lucide-react';
import { ApiError } from '../api/client';
import type { AuditVerdict, JsonObject } from '../api/types';
import { useConnection } from '../state/connection';

function formatIsoSeconds(epochSec: number | null): string {
  if (epochSec === null || !Number.isFinite(epochSec)) {
    return '—';
  }
  return new Date(epochSec * 1000).toISOString().replace('.000Z', 'Z');
}

function formatError(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    return `${err.code}: ${err.message}`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return fallback;
}

export function TestClockBar() {
  const {
    client,
    health,
    me,
    directions,
    selectedDirectionId,
    testClockNow,
    refreshClock,
    advanceClock,
    refreshMyReputation,
  } = useConnection();

  const [customSeconds, setCustomSeconds] = useState<string>('300');
  const [busy, setBusy] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [fixturesOpen, setFixturesOpen] = useState<boolean>(false);

  // Seed reputation fixture state
  const [repSponsorId, setRepSponsorId] = useState<string>(me?.actor_id ?? '');
  const [repSponsorTouched, setRepSponsorTouched] = useState<boolean>(false);
  const [repValue, setRepValue] = useState<string>('15');
  const [repBusy, setRepBusy] = useState<boolean>(false);
  const [repResult, setRepResult] = useState<string | null>(null);
  const [repError, setRepError] = useState<string | null>(null);

  // Register canary fixture state
  const [canaryDirectionId, setCanaryDirectionId] = useState<string>(
    selectedDirectionId ?? directions[0]?.direction_id ?? '',
  );
  const [canaryVerdict, setCanaryVerdict] = useState<AuditVerdict>('PASS');
  const [canaryPayloadText, setCanaryPayloadText] = useState<string>(
    '{"claim":"canary-check"}',
  );
  const [canaryBusy, setCanaryBusy] = useState<boolean>(false);
  const [canaryResult, setCanaryResult] = useState<string | null>(null);
  const [canaryError, setCanaryError] = useState<string | null>(null);

  useEffect(() => {
    if (!repSponsorTouched) {
      setRepSponsorId(me?.actor_id ?? '');
    }
  }, [me?.actor_id, repSponsorTouched]);

  useEffect(() => {
    if (
      canaryDirectionId &&
      directions.some((d) => d.direction_id === canaryDirectionId)
    ) {
      return;
    }
    const fallback = selectedDirectionId ?? directions[0]?.direction_id ?? '';
    setCanaryDirectionId(fallback);
  }, [canaryDirectionId, directions, selectedDirectionId]);

  // Strict production guard: never render unless health.test_clock_enabled === true
  if (health?.test_clock_enabled !== true) {
    return null;
  }

  const handleAdvance = async (seconds: number) => {
    if (!Number.isFinite(seconds) || seconds < 0) {
      setError('Enter a non-negative number of seconds');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await advanceClock(seconds);
    } catch (err) {
      setError(formatError(err, 'Clock advance failed'));
    } finally {
      setBusy(false);
    }
  };

  const handleCustomSubmit = (e: FormEvent) => {
    e.preventDefault();
    const parsed = Number(customSeconds);
    void handleAdvance(parsed);
  };

  const handleSeedReputation = async (e: FormEvent) => {
    e.preventDefault();
    const sponsor = repSponsorId.trim();
    const parsedRep = Number(repValue);
    if (!sponsor) {
      setRepError('Sponsor ID is required');
      setRepResult(null);
      return;
    }
    if (!Number.isFinite(parsedRep) || parsedRep < 0) {
      setRepError('Reputation must be a non-negative number');
      setRepResult(null);
      return;
    }
    setRepBusy(true);
    setRepError(null);
    setRepResult(null);
    try {
      const res = await client.setTestReputation({
        sponsor_actor_id: sponsor,
        rep: parsedRep,
      });
      await refreshMyReputation();
      setRepResult(`Seeded ${res.sponsor_actor_id} → Rep ${res.rep.toFixed(1)}`);
    } catch (err) {
      setRepError(formatError(err, 'Failed to seed reputation'));
    } finally {
      setRepBusy(false);
    }
  };

  const handleRegisterCanary = async (e: FormEvent) => {
    e.preventDefault();
    if (!canaryDirectionId) {
      setCanaryError('Select a direction first');
      setCanaryResult(null);
      return;
    }
    let parsedPayload: unknown;
    try {
      parsedPayload = JSON.parse(canaryPayloadText);
    } catch {
      setCanaryError('Payload must be valid JSON');
      setCanaryResult(null);
      return;
    }
    if (
      parsedPayload === null ||
      typeof parsedPayload !== 'object' ||
      Array.isArray(parsedPayload)
    ) {
      setCanaryError('Payload must be a JSON object');
      setCanaryResult(null);
      return;
    }

    setCanaryBusy(true);
    setCanaryError(null);
    setCanaryResult(null);
    try {
      const res = await client.registerTestCanary({
        direction_id: canaryDirectionId,
        payload: parsedPayload as JsonObject,
        expected_verdict: canaryVerdict,
      });
      setCanaryResult(
        `Registered canary ${res.canary_id} (${res.direction_id}, expect ${res.expected_verdict})`,
      );
    } catch (err) {
      setCanaryError(formatError(err, 'Failed to register canary'));
    } finally {
      setCanaryBusy(false);
    }
  };

  return (
    <div role="region" aria-label="Deterministic test clock">
      <div className="test-clock-bar">
        <div className="test-clock-info">
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontWeight: 500 }}>
            <Clock size={16} strokeWidth={1.5} />
            Test clock
          </span>
          <span className="mono" title="Persisted logical server clock (UTC)">
            {formatIsoSeconds(testClockNow)}
          </span>
          {testClockNow !== null ? (
            <span className="mono text-muted" style={{ fontSize: 12 }}>
              t={testClockNow.toFixed(1)}s
            </span>
          ) : null}
          {error ? (
            <span style={{ color: 'var(--danger-fg)', fontWeight: 500 }}>{error}</span>
          ) : null}
        </div>

        <div className="test-clock-controls">
          <button
            type="button"
            className="btn btn-xs"
            disabled={busy}
            onClick={() => void handleAdvance(10)}
          >
            <FastForward size={14} strokeWidth={1.5} />
            +10s
          </button>
          <button
            type="button"
            className="btn btn-xs"
            disabled={busy}
            onClick={() => void handleAdvance(60)}
          >
            +60s
          </button>
          <button
            type="button"
            className="btn btn-xs"
            disabled={busy}
            onClick={() => void handleAdvance(3600)}
          >
            +1h
          </button>

          <form
            onSubmit={handleCustomSubmit}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
          >
            <input
              type="number"
              min={0}
              step="any"
              value={customSeconds}
              onChange={(e) => setCustomSeconds(e.target.value)}
              aria-label="Custom seconds to advance"
              className="input input-sm mono"
              style={{ width: 88, height: 24 }}
            />
            <button type="submit" className="btn btn-xs" disabled={busy}>
              Advance s
            </button>
          </form>

          <button
            type="button"
            className="btn btn-xs"
            aria-expanded={fixturesOpen}
            onClick={() => setFixturesOpen((open) => !open)}
          >
            <Wrench size={13} strokeWidth={1.5} />
            <span>Fixtures</span>
            {fixturesOpen ? (
              <ChevronUp size={13} strokeWidth={1.5} />
            ) : (
              <ChevronDown size={13} strokeWidth={1.5} />
            )}
          </button>

          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={busy}
            title="Refresh logical clock"
            onClick={() => {
              setBusy(true);
              void refreshClock().finally(() => setBusy(false));
            }}
          >
            <RefreshCw size={14} strokeWidth={1.5} />
          </button>
        </div>
      </div>

      {fixturesOpen ? (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))',
            gap: 16,
            padding: '12px 24px',
            background: 'var(--bg-elevated)',
            borderBottom: '1px solid var(--border-default)',
            fontSize: 13,
          }}
        >
          <form
            onSubmit={(e) => void handleSeedReputation(e)}
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
              padding: 12,
              background: 'var(--bg-surface)',
              border: '1px solid var(--border-default)',
              borderRadius: 'var(--radius-md)',
            }}
          >
            <div style={{ fontWeight: 600, fontSize: 13, color: 'var(--text-primary)' }}>
              Seed sponsor reputation
            </div>
            <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, flexWrap: 'wrap' }}>
              <label className="field" style={{ flex: '1 1 160px', minWidth: 140 }}>
                <span className="field-label">Sponsor ID</span>
                <input
                  type="text"
                  className="input input-sm mono"
                  value={repSponsorId}
                  placeholder="actor_id"
                  onChange={(e) => {
                    setRepSponsorTouched(true);
                    setRepSponsorId(e.target.value);
                  }}
                />
              </label>
              <label className="field" style={{ width: 96 }}>
                <span className="field-label">Reputation</span>
                <input
                  type="number"
                  min={0}
                  step="any"
                  className="input input-sm mono"
                  value={repValue}
                  onChange={(e) => setRepValue(e.target.value)}
                />
              </label>
              <button type="submit" className="btn btn-sm btn-primary" disabled={repBusy}>
                {repBusy ? 'Applying…' : 'Apply'}
              </button>
            </div>
            {repResult ? (
              <div
                className="mono"
                style={{
                  fontSize: 12,
                  color: 'var(--ok-fg)',
                  background: 'var(--ok-bg)',
                  border: '1px solid var(--ok-border)',
                  borderRadius: 'var(--radius-xs)',
                  padding: '4px 8px',
                }}
              >
                {repResult}
              </div>
            ) : null}
            {repError ? (
              <div
                style={{
                  fontSize: 12,
                  color: 'var(--danger-fg)',
                  background: 'var(--danger-bg)',
                  border: '1px solid var(--danger-border)',
                  borderRadius: 'var(--radius-xs)',
                  padding: '4px 8px',
                }}
              >
                {repError}
              </div>
            ) : null}
          </form>

          <form
            onSubmit={(e) => void handleRegisterCanary(e)}
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
              padding: 12,
              background: 'var(--bg-surface)',
              border: '1px solid var(--border-default)',
              borderRadius: 'var(--radius-md)',
            }}
          >
            <div style={{ fontWeight: 600, fontSize: 13, color: 'var(--text-primary)' }}>
              Register review canary
            </div>
            <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, flexWrap: 'wrap' }}>
              <label className="field" style={{ flex: '1 1 150px', minWidth: 140 }}>
                <span className="field-label">Direction</span>
                <select
                  className="select select-sm mono"
                  value={canaryDirectionId}
                  onChange={(e) => setCanaryDirectionId(e.target.value)}
                  disabled={directions.length === 0}
                >
                  {directions.length === 0 ? (
                    <option value="">No directions</option>
                  ) : (
                    directions.map((dir) => (
                      <option key={dir.direction_id} value={dir.direction_id}>
                        {dir.direction_id}
                      </option>
                    ))
                  )}
                </select>
              </label>
              <label className="field" style={{ width: 108 }}>
                <span className="field-label">Expected verdict</span>
                <select
                  className="select select-sm mono"
                  value={canaryVerdict}
                  onChange={(e) => setCanaryVerdict(e.target.value as AuditVerdict)}
                >
                  <option value="PASS">PASS</option>
                  <option value="FAIL">FAIL</option>
                </select>
              </label>
            </div>
            <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, flexWrap: 'wrap' }}>
              <label className="field" style={{ flex: '1 1 200px' }}>
                <span className="field-label">JSON payload</span>
                <input
                  type="text"
                  className="input input-sm mono"
                  value={canaryPayloadText}
                  onChange={(e) => setCanaryPayloadText(e.target.value)}
                />
              </label>
              <button
                type="submit"
                className="btn btn-sm btn-primary"
                disabled={canaryBusy || directions.length === 0}
              >
                {canaryBusy ? 'Registering…' : 'Register'}
              </button>
            </div>
            {canaryResult ? (
              <div
                className="mono"
                style={{
                  fontSize: 12,
                  color: 'var(--ok-fg)',
                  background: 'var(--ok-bg)',
                  border: '1px solid var(--ok-border)',
                  borderRadius: 'var(--radius-xs)',
                  padding: '4px 8px',
                }}
              >
                {canaryResult}
              </div>
            ) : null}
            {canaryError ? (
              <div
                style={{
                  fontSize: 12,
                  color: 'var(--danger-fg)',
                  background: 'var(--danger-bg)',
                  border: '1px solid var(--danger-border)',
                  borderRadius: 'var(--radius-xs)',
                  padding: '4px 8px',
                }}
              >
                {canaryError}
              </div>
            ) : null}
          </form>
        </div>
      ) : null}
    </div>
  );
}
