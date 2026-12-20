import type {
  DirectionStatus,
  DisputeStatus,
  LeaseStatus,
  NodeStage,
} from '../api/types';

const STAGE_LABELS: Record<NodeStage, string> = {
  PROPOSAL: 'Proposal',
  VERIFIED: 'Verified',
  EVIDENCED: 'Evidenced',
  ACCEPTED: 'Accepted',
  REJECTED: 'Rejected',
  EXPIRED: 'Expired',
};

export interface StageBadgeProps {
  stage: NodeStage;
  tainted?: boolean;
  compact?: boolean;
}

export function StageBadge({ stage, tainted = false, compact = false }: StageBadgeProps) {
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      <span className={`badge badge-stage-${stage}`}>
        {compact ? stage.slice(0, 4) : STAGE_LABELS[stage]}
      </span>
      {tainted ? (
        <span className="badge badge-tainted" title="Broken ancestor pin quarantine">
          Tainted
        </span>
      ) : null}
    </span>
  );
}

const DIRECTION_STATUS_META: Record<
  DirectionStatus,
  { label: string; tone: string }
> = {
  ACTIVE: { label: 'Active', tone: 'badge-ok' },
  PENDING_APPROVAL: { label: 'Pending approval', tone: 'badge-warn' },
  ARCHIVED: { label: 'Archived', tone: '' },
  DENIED: { label: 'Denied', tone: 'badge-danger' },
};

export function DirectionStatusBadge({ status }: { status: DirectionStatus }) {
  const meta = DIRECTION_STATUS_META[status];
  return <span className={`badge ${meta.tone}`}>{meta.label}</span>;
}

const DISPUTE_STATUS_META: Record<DisputeStatus, { label: string; tone: string }> = {
  OPEN: { label: 'Open', tone: 'badge-warn' },
  DISMISSED: { label: 'Dismissed', tone: '' },
  EXPIRED: { label: 'Expired', tone: '' },
  SUPERSEDED: { label: 'Superseded', tone: '' },
  UPHELD_ROLLBACK: { label: 'Upheld rollback', tone: 'badge-tainted' },
  UPHELD_KILL: { label: 'Upheld kill', tone: 'badge-danger' },
};

export function DisputeStatusBadge({ status }: { status: DisputeStatus }) {
  const meta = DISPUTE_STATUS_META[status];
  return <span className={`badge ${meta.tone}`}>{meta.label}</span>;
}

const LEASE_STATUS_META: Record<LeaseStatus, { label: string; tone: string }> = {
  active: { label: 'Active', tone: 'badge-ok' },
  completed: { label: 'Completed', tone: '' },
  invalidated: { label: 'Invalidated', tone: 'badge-danger' },
  expired: { label: 'Expired', tone: 'badge-warn' },
};

export function LeaseStatusBadge({ status }: { status: LeaseStatus }) {
  const meta = LEASE_STATUS_META[status];
  return <span className={`badge ${meta.tone}`}>{meta.label}</span>;
}
