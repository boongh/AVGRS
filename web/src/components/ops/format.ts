import { useEffect, useState } from 'react';
import { ApiError } from '../../api/client';
import type { ActivityKind, WorkKind } from '../../api/types';

/**
 * Compact monospace identifier display (preserves full string in title attr).
 */
export function shortId(id: string | null | undefined, maxLen = 12): string {
  if (!id) return '—';
  if (id.length <= maxLen) return id;
  return `${id.slice(0, maxLen)}…`;
}

/**
 * Formats an epoch-seconds timestamp in a uniform tabular format (YYYY-MM-DD HH:MM:SS).
 */
export function formatTimestamp(ts: number | null | undefined): string {
  if (ts === null || ts === undefined || !Number.isFinite(ts)) {
    return '—';
  }
  const d = new Date(ts * 1000);
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const min = String(d.getMinutes()).padStart(2, '0');
  const sec = String(d.getSeconds()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd} ${hh}:${min}:${sec}`;
}

/**
 * Formats a compact duration in seconds (e.g. "2h 14m", "4m 12s", "18s").
 */
export function formatDuration(seconds: number): string {
  const abs = Math.max(0, Math.floor(Math.abs(seconds)));
  if (abs < 60) return `${abs}s`;
  const mins = Math.floor(abs / 60);
  const secs = abs % 60;
  if (mins < 60) return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hours < 24) return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`;
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  return remHours > 0 ? `${days}d ${remHours}h` : `${days}d`;
}

export function formatRelativeTime(ts: number | null | undefined, now: number): string {
  if (ts === null || ts === undefined || !Number.isFinite(ts)) return '—';
  const delta = now - ts;
  if (Math.abs(delta) < 1) return 'now';
  if (delta > 0) return `${formatDuration(delta)} ago`;
  return `in ${formatDuration(-delta)}`;
}

export interface CountdownView {
  label: string;
  remainingSec: number | null;
  urgency: 'none' | 'normal' | 'soon' | 'overdue';
}

export function formatCountdown(
  deadline: number | null | undefined,
  now: number,
): CountdownView {
  if (deadline === null || deadline === undefined || !Number.isFinite(deadline)) {
    return { label: '—', remainingSec: null, urgency: 'none' };
  }
  const remaining = deadline - now;
  if (remaining <= 0) {
    return {
      label: `Overdue ${formatDuration(-remaining)}`,
      remainingSec: remaining,
      urgency: 'overdue',
    };
  }
  return {
    label: formatDuration(remaining),
    remainingSec: remaining,
    urgency: remaining <= 30 ? 'soon' : 'normal',
  };
}

/**
 * Live 1-second clock hook aligned with AVGRS effectiveNow() (uses deterministic
 * testClockNow when test-clock mode is enabled, wall clock otherwise).
 */
export function useLiveNow(
  effectiveNow: () => number,
  testClockNow: number | null,
  isTestClockEnabled: boolean,
): number {
  const [now, setNow] = useState<number>(() => effectiveNow());

  useEffect(() => {
    setNow(effectiveNow());
    if (isTestClockEnabled) {
      // Deterministic logical clock only advances via test clock endpoints
      return;
    }
    const timer = window.setInterval(() => {
      setNow(effectiveNow());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [effectiveNow, testClockNow, isTestClockEnabled]);

  return now;
}

const WORK_KIND_LABELS: Record<WorkKind, string> = {
  SEMANTIC_AUDIT: 'Semantic audit',
  EVIDENCE_RUN: 'Evidence run',
  ACCEPTANCE_REVIEW: 'Acceptance review',
  DISPUTE_REVIEW: 'Dispute review',
  REPIN_REVIEW: 'Re-pin review',
};

export function formatWorkKind(kind: WorkKind): string {
  return WORK_KIND_LABELS[kind] ?? kind;
}

export function isStageAdvancingWorkKind(kind: WorkKind): boolean {
  return kind !== 'DISPUTE_REVIEW' && kind !== 'REPIN_REVIEW';
}

const ACTIVITY_KIND_LABELS: Record<ActivityKind, string> = {
  node_event: 'Node event',
  attestation: 'Attestation',
  dispute: 'Dispute',
  lease: 'Lease',
  direction_event: 'Direction event',
  friction: 'Friction',
};

export function formatActivityKind(kind: ActivityKind): string {
  return ACTIVITY_KIND_LABELS[kind] ?? kind;
}

export function extractErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    return `${err.code}: ${err.message}`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'Request failed';
}

export interface ExternalRefScheme {
  label: string;
  href: string | null;
}

/**
 * Classifies canonical external refs (arxiv:, doi:, http(s)://) and returns a
 * safe clickable URL (never javascript: or data:).
 */
export function describeExternalRef(canonicalUri: string): ExternalRefScheme {
  const trimmed = canonicalUri.trim();
  const lower = trimmed.toLowerCase();
  if (lower.startsWith('arxiv:')) {
    const id = trimmed.slice(6).trim();
    return {
      label: 'arXiv',
      href: id ? `https://arxiv.org/abs/${encodeURIComponent(id)}` : null,
    };
  }
  if (lower.startsWith('doi:')) {
    const id = trimmed.slice(4).trim();
    return {
      label: 'DOI',
      href: id ? `https://doi.org/${id}` : null,
    };
  }
  if (lower.startsWith('https://') || lower.startsWith('http://')) {
    return {
      label: 'HTTP',
      href: trimmed,
    };
  }
  return {
    label: 'URI',
    href: null,
  };
}
