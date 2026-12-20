import { useEffect, useState } from 'react';
import {
  History,
  Pause,
  Play,
  Radio,
  SkipBack,
  SkipForward,
} from 'lucide-react';
import type { EventKind } from '../../api/types';
import { formatShortTime, formatTimestamp, shortId } from './formatters';

export interface TimelineTick {
  timestamp: number;
  nodeId: string;
  kind: EventKind;
  txId: string;
  actorId: string;
  label: string;
}

export interface TimeScrubberProps {
  ticks: TimelineTick[];
  loading: boolean;
  isReplaying: boolean;
  currentIndex: number;
  onChangeIndex: (index: number) => void;
  onEnterReplay: () => void;
  onExitReplay: () => void;
}

export function TimeScrubber({
  ticks,
  loading,
  isReplaying,
  currentIndex,
  onChangeIndex,
  onEnterReplay,
  onExitReplay,
}: TimeScrubberProps) {
  const [playing, setPlaying] = useState(false);
  const [speedMs, setSpeedMs] = useState<number>(700);

  const maxIndex = Math.max(0, ticks.length - 1);
  const clampedIndex = Math.max(0, Math.min(maxIndex, currentIndex));
  const activeTick = ticks[clampedIndex] ?? null;

  useEffect(() => {
    if (!isReplaying || !playing) return;
    if (clampedIndex >= maxIndex) {
      setPlaying(false);
      return;
    }
    const id = window.setTimeout(() => {
      onChangeIndex(clampedIndex + 1);
    }, speedMs);
    return () => window.clearTimeout(id);
  }, [clampedIndex, isReplaying, maxIndex, onChangeIndex, playing, speedMs]);

  // Stop playback when leaving replay mode
  useEffect(() => {
    if (!isReplaying) setPlaying(false);
  }, [isReplaying]);

  const firstTick = ticks[0];
  const lastTick = ticks[ticks.length - 1];
  const minTs = firstTick ? firstTick.timestamp : null;
  const maxTs = lastTick ? lastTick.timestamp : null;
  const span = minTs !== null && maxTs !== null && maxTs > minTs ? maxTs - minTs : 1;

  const togglePlay = () => {
    if (!isReplaying) {
      onEnterReplay();
      if (clampedIndex >= maxIndex) {
        onChangeIndex(0);
      }
      setPlaying(true);
      return;
    }
    if (!playing && clampedIndex >= maxIndex) {
      onChangeIndex(0);
      setPlaying(true);
      return;
    }
    setPlaying((p) => !p);
  };

  return (
    <div className={`scrubber-bar ${isReplaying ? 'replay-active' : ''}`}>
      <div className="scrubber-row">
        <div className="toolbar-group">
          <span
            className={`badge ${isReplaying ? 'badge-tainted' : 'badge-ok'}`}
            style={{ gap: 6 }}
          >
            {isReplaying ? (
              <History size={12} strokeWidth={1.75} />
            ) : (
              <Radio size={12} strokeWidth={1.75} />
            )}
            <span>{isReplaying ? 'Replay mode' : 'Live graph'}</span>
          </span>

          {ticks.length > 0 ? (
            <div className="toolbar-group" style={{ gap: 4 }}>
              <button
                type="button"
                className="btn btn-xs"
                disabled={isReplaying && clampedIndex <= 0}
                onClick={() => {
                  setPlaying(false);
                  if (!isReplaying) {
                    onEnterReplay();
                    onChangeIndex(Math.max(0, maxIndex - 1));
                  } else {
                    onChangeIndex(Math.max(0, clampedIndex - 1));
                  }
                }}
                title="Previous event"
                aria-label="Previous event"
              >
                <SkipBack size={13} strokeWidth={1.5} />
              </button>

              <button
                type="button"
                className={`btn btn-xs ${playing ? 'btn-primary' : ''}`}
                onClick={togglePlay}
                title={playing ? 'Pause replay' : 'Play event replay'}
              >
                {playing ? (
                  <>
                    <Pause size={13} strokeWidth={1.5} />
                    <span>Pause</span>
                  </>
                ) : (
                  <>
                    <Play size={13} strokeWidth={1.5} />
                    <span>Play</span>
                  </>
                )}
              </button>

              <button
                type="button"
                className="btn btn-xs"
                disabled={!isReplaying || clampedIndex >= maxIndex}
                onClick={() => {
                  setPlaying(false);
                  onChangeIndex(Math.min(maxIndex, clampedIndex + 1));
                }}
                title="Next event"
                aria-label="Next event"
              >
                <SkipForward size={13} strokeWidth={1.5} />
              </button>

              <select
                className="select select-sm mono"
                style={{ width: 'auto', height: 24, padding: '0 6px', fontSize: 12 }}
                aria-label="Replay speed"
                value={speedMs}
                onChange={(e) => setSpeedMs(Number(e.target.value))}
              >
                <option value={1000}>1x</option>
                <option value={500}>2x</option>
                <option value={250}>4x</option>
              </select>
            </div>
          ) : null}
        </div>

        <div className="scrubber-track-wrap">
          {ticks.length > 1 ? (
            <>
              <input
                type="range"
                className="scrubber-range"
                min={0}
                max={maxIndex}
                step={1}
                value={isReplaying ? clampedIndex : maxIndex}
                aria-label="Replay timeline scrubber"
                onChange={(e) => {
                  setPlaying(false);
                  const idx = Number(e.target.value);
                  if (!isReplaying) onEnterReplay();
                  onChangeIndex(idx);
                }}
              />
              {/* Event wave markers (highlighting TX_VOIDED undo/redo and NODE_REJECTED) */}
              <div className="scrubber-markers" aria-hidden="true">
                {ticks.map((tick, idx) => {
                  if (tick.kind !== 'TX_VOIDED' && tick.kind !== 'NODE_REJECTED') {
                    return null;
                  }
                  const pct =
                    maxIndex > 0 ? (idx / maxIndex) * 100 : ((tick.timestamp - (minTs ?? 0)) / span) * 100;
                  return (
                    <span
                      key={`${tick.txId}-${idx}`}
                      className="scrubber-marker"
                      style={{
                        left: `${pct}%`,
                        background:
                          tick.kind === 'TX_VOIDED'
                            ? 'var(--taint-stroke)'
                            : 'var(--danger-solid)',
                      }}
                      title={`${tick.kind} on ${tick.nodeId}`}
                    />
                  );
                })}
              </div>
            </>
          ) : (
            <span className="text-muted" style={{ fontSize: 12.5 }}>
              {loading
                ? 'Loading event timeline for replay'
                : ticks.length === 1
                  ? '1 recorded event in direction'
                  : 'No node events recorded yet for replay'}
            </span>
          )}
        </div>

        <div className="toolbar-group">
          {isReplaying ? (
            <button
              type="button"
              className="btn btn-primary btn-xs"
              onClick={() => {
                setPlaying(false);
                onExitReplay();
              }}
            >
              Return to live
            </button>
          ) : ticks.length > 1 ? (
            <button
              type="button"
              className="btn btn-xs"
              onClick={() => {
                onEnterReplay();
                onChangeIndex(0);
              }}
            >
              Replay from start
            </button>
          ) : null}
        </div>
      </div>

      {ticks.length > 0 ? (
        <div
          className="scrubber-row mono"
          style={{ fontSize: 12, color: 'var(--text-secondary)' }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            {isReplaying && activeTick ? (
              <>
                <span>
                  Step {clampedIndex + 1}/{ticks.length}
                </span>
                <span>
                  <strong>{activeTick.kind}</strong> on {shortId(activeTick.nodeId, 18)} (
                  {activeTick.label}) by {activeTick.actorId}
                </span>
              </>
            ) : (
              <>
                <span>
                  {ticks.length} node {ticks.length === 1 ? 'event' : 'events'} indexed
                </span>
                <span>
                  {ticks.filter((t) => t.kind === 'TX_VOIDED').length} void/redo waves
                </span>
              </>
            )}
          </div>
          <div className="tabular text-muted">
            {isReplaying && activeTick
              ? formatTimestamp(activeTick.timestamp)
              : minTs !== null && maxTs !== null
                ? `${formatShortTime(minTs)} to ${formatShortTime(maxTs)} UTC`
                : '—'}
          </div>
        </div>
      ) : null}
    </div>
  );
}
