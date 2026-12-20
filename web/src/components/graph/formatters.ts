import { useEffect, useState } from 'react';
import type { JsonObject } from '../../api/types';

export function shortId(id: string, maxLen = 18): string {
  if (id.length <= maxLen) return id;
  const prefix = Math.max(6, Math.floor((maxLen - 3) / 2));
  const suffix = Math.max(4, maxLen - prefix - 3);
  return `${id.slice(0, prefix)}...${id.slice(-suffix)}`;
}

export function shortHash(hash: string): string {
  if (hash.length <= 14) return hash;
  return `${hash.slice(0, 8)}...${hash.slice(-6)}`;
}

export function formatTimestamp(epochSeconds: number | null | undefined): string {
  if (epochSeconds === null || epochSeconds === undefined || !Number.isFinite(epochSeconds)) {
    return '—';
  }
  const d = new Date(epochSeconds * 1000);
  if (Number.isNaN(d.getTime())) return String(epochSeconds);
  const yyyy = d.getUTCFullYear();
  const mm = String(d.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(d.getUTCDate()).padStart(2, '0');
  const hh = String(d.getUTCHours()).padStart(2, '0');
  const min = String(d.getUTCMinutes()).padStart(2, '0');
  const sec = String(d.getUTCSeconds()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd} ${hh}:${min}:${sec} UTC`;
}

export function formatShortTime(epochSeconds: number | null | undefined): string {
  if (epochSeconds === null || epochSeconds === undefined || !Number.isFinite(epochSeconds)) {
    return '—';
  }
  const d = new Date(epochSeconds * 1000);
  if (Number.isNaN(d.getTime())) return String(epochSeconds);
  const hh = String(d.getUTCHours()).padStart(2, '0');
  const min = String(d.getUTCMinutes()).padStart(2, '0');
  const sec = String(d.getUTCSeconds()).padStart(2, '0');
  return `${hh}:${min}:${sec}`;
}

export function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds)) return '—';
  const abs = Math.max(0, Math.round(seconds));
  if (abs < 60) return `${abs}s`;
  const mins = Math.floor(abs / 60);
  const secs = abs % 60;
  if (mins < 60) return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hrs < 24) return remMins > 0 ? `${hrs}h ${remMins}m` : `${hrs}h`;
  const days = Math.floor(hrs / 24);
  const remHrs = hrs % 24;
  return remHrs > 0 ? `${days}d ${remHrs}h` : `${days}d`;
}

export function formatCountdown(
  targetEpoch: number | null | undefined,
  nowEpoch: number,
  expiredLabel = 'Expired',
): { label: string; expired: boolean; remainingSec: number } {
  if (targetEpoch === null || targetEpoch === undefined || !Number.isFinite(targetEpoch)) {
    return { label: 'None', expired: false, remainingSec: 0 };
  }
  const diff = targetEpoch - nowEpoch;
  if (diff <= 0) {
    return {
      label: `${expiredLabel} (${formatDuration(-diff)} ago)`,
      expired: true,
      remainingSec: 0,
    };
  }
  return {
    label: `${formatDuration(diff)} remaining`,
    expired: false,
    remainingSec: diff,
  };
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

export function formatMetricValue(val: number | undefined): string {
  if (val === undefined || !Number.isFinite(val)) return '—';
  if (Math.abs(val) >= 1000) return val.toFixed(1);
  if (Number.isInteger(val)) return String(val);
  return val.toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
}

export function extractNodeTitle(payload: JsonObject | undefined): string | null {
  if (!payload || typeof payload !== 'object') return null;
  for (const key of ['title', 'name', 'hypothesis', 'summary']) {
    const val = payload[key];
    if (typeof val === 'string' && val.trim().length > 0) {
      return val.trim();
    }
  }
  return null;
}

/**
 * Returns a live epoch-second timestamp that ticks every second in wall-clock
 * mode and stays locked to the deterministic test clock when active.
 */
export function useLiveNow(
  effectiveNow: () => number,
  isTestClock: boolean,
  testClockNow: number | null,
): number {
  const [now, setNow] = useState<number>(() => effectiveNow());

  useEffect(() => {
    setNow(effectiveNow());
    if (isTestClock) return;
    const id = window.setInterval(() => {
      setNow(Date.now() / 1000);
    }, 1000);
    return () => window.clearInterval(id);
  }, [effectiveNow, isTestClock, testClockNow]);

  return now;
}
