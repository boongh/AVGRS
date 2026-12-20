import { useState, type FormEvent } from 'react';
import { Clock, FastForward, RefreshCw } from 'lucide-react';
import { ApiError } from '../api/client';
import { useConnection } from '../state/connection';

function formatIsoSeconds(epochSec: number | null): string {
  if (epochSec === null || !Number.isFinite(epochSec)) {
    return '—';
  }
  return new Date(epochSec * 1000).toISOString().replace('.000Z', 'Z');
}

export function TestClockBar() {
  const { health, testClockNow, refreshClock, advanceClock } = useConnection();
  const [customSeconds, setCustomSeconds] = useState<string>('300');
  const [busy, setBusy] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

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
      setError(
        err instanceof ApiError
          ? `${err.code}: ${err.message}`
          : err instanceof Error
            ? err.message
            : 'Clock advance failed',
      );
    } finally {
      setBusy(false);
    }
  };

  const handleCustomSubmit = (e: FormEvent) => {
    e.preventDefault();
    const parsed = Number(customSeconds);
    void handleAdvance(parsed);
  };

  return (
    <div className="test-clock-bar" role="region" aria-label="Deterministic test clock">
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
  );
}
