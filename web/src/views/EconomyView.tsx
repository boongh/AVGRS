import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from 'react';
import {
  AlertTriangle,
  EyeOff,
  Lock,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react';
import { ApiError } from '../api/client';
import { IS_BETA } from '../beta';
import type {
  AdminCanariesSummaryResponse,
  AdminRepLedgerResponse,
  AdminRepPairsResponse,
  AdminReputationResponse,
  AdminSchedulerResponse,
  JsonObject,
  RepLedgerEntry,
} from '../api/types';
import { AuthRequiredState } from '../components/ops/AuthRequiredState';
import {
  extractErrorMessage,
  formatCountdown,
  formatDuration,
  formatRelativeTime,
  formatTimestamp,
  formatWorkKind,
  isStageAdvancingWorkKind,
  shortId,
  useLiveNow,
} from '../components/ops/format';
import { useConnection } from '../state/connection';
import '../components/ops/ops.css';
import './economy.css';

type EconomyTabId = 'reputation' | 'ledger' | 'pairs' | 'canaries-scheduler';

const LEDGER_KINDS: readonly string[] = [
  'INIT',
  'CREDIT_PENDING',
  'CREDIT_SETTLED',
  'CREDIT_VOIDED',
  'CREDIT_CLAWBACK',
  'BOUNTY_PENDING',
  'BOUNTY_SETTLED',
  'BOUNTY_VOIDED',
  'BOUNTY_CLAWBACK',
  'SLASH',
  'RESTORE',
  'FRIVOLOUS_DISPUTE_SLASH',
  'CANARY_CREDIT',
  'CANARY_SLASH',
] as const;

const LEDGER_PAGE_LIMIT = 50;

interface PolicyFieldSpec {
  key: string;
  label: string;
  format?: 'number' | 'duration' | 'percent' | 'integer';
}

const REPUTATION_POLICY_FIELDS: readonly PolicyFieldSpec[] = [
  { key: 'initial_rep', label: 'Initial reputation', format: 'number' },
  { key: 'audit_min_rep', label: 'Semantic audit min rep', format: 'number' },
  { key: 'review_min_rep', label: 'Acceptance review min rep', format: 'number' },
  { key: 'dispute_min_rep', label: 'Dispute arbiter min rep', format: 'number' },
  { key: 'repin_min_rep', label: 'Re-pin review min rep', format: 'number' },
  { key: 'w_max', label: 'Max draw weight (w_max)', format: 'number' },
  { key: 'base_rep_gain', label: 'Base rep gain', format: 'number' },
  { key: 'evidence_rep_gain', label: 'Evidence rep gain', format: 'number' },
  { key: 'epoch_gain_cap', label: 'Epoch gain cap', format: 'number' },
  { key: 'epoch_duration_sec', label: 'Epoch duration', format: 'duration' },
  { key: 'settle_window_sec', label: 'Settlement window', format: 'duration' },
  { key: 'max_settlement_hold_sec', label: 'Max settlement hold', format: 'duration' },
  { key: 'min_slash', label: 'Minimum slash', format: 'number' },
  { key: 'semantic_slash_lambda', label: 'Semantic slash lambda', format: 'percent' },
  { key: 'evidence_slash_lambda', label: 'Evidence slash lambda', format: 'percent' },
  { key: 'acceptance_slash_lambda', label: 'Acceptance slash lambda', format: 'percent' },
  { key: 'bounty_fraction', label: 'Challenger bounty share', format: 'percent' },
  { key: 'dispute_bond_rep', label: 'Dispute bond escrow', format: 'number' },
  { key: 'frivolous_lambda', label: 'Frivolous slash lambda', format: 'percent' },
  { key: 'rollback_slash_cooldown_sec', label: 'Rollback slash cooldown', format: 'duration' },
  { key: 'dispute_cooldown_sec', label: 'Dispute cooldown', format: 'duration' },
  { key: 'frivolous_cooldown_sec', label: 'Frivolous dispute cooldown', format: 'duration' },
  { key: 'dismissal_threshold', label: 'Dismissal streak threshold', format: 'integer' },
  { key: 'dismissal_cooldown_sec', label: 'Dismissal streak cooldown', format: 'duration' },
];

const SCHEDULER_POLICY_FIELDS: readonly PolicyFieldSpec[] = [
  { key: 'assignment_ttl_sec', label: 'Assignment TTL', format: 'duration' },
  { key: 'idle_cooldown_sec', label: 'Idle expiry cooldown', format: 'duration' },
  { key: 'max_release_backoff_sec', label: 'Max release backoff', format: 'duration' },
  {
    key: 'max_active_proposals_per_sponsor',
    label: 'Max active proposals / sponsor',
    format: 'integer',
  },
];

function formatRep(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—';
  }
  return value.toFixed(2);
}

function formatSignedDelta(value: number): string {
  if (!Number.isFinite(value)) return '—';
  if (value > 0) return `+${value.toFixed(2)}`;
  if (value < 0) return value.toFixed(2);
  return '0.00';
}

function formatPolicyValue(
  config: JsonObject,
  spec: PolicyFieldSpec,
): string {
  const raw = config[spec.key];
  if (raw === null || raw === undefined) {
    return '—';
  }
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    switch (spec.format) {
      case 'duration':
        return formatDuration(raw);
      case 'percent':
        return `${Math.round(raw * 1000) / 10}%`;
      case 'integer':
        return String(Math.round(raw));
      case 'number':
      default:
        return Number.isInteger(raw) ? `${raw}.0` : raw.toFixed(2);
    }
  }
  if (typeof raw === 'boolean') {
    return raw ? 'Enabled' : 'Disabled';
  }
  return String(raw);
}

function ledgerKindBadgeClass(kind: string): string {
  switch (kind) {
    case 'CREDIT_SETTLED':
    case 'BOUNTY_SETTLED':
    case 'CANARY_CREDIT':
    case 'RESTORE':
      return 'badge badge-ok';
    case 'CREDIT_PENDING':
    case 'BOUNTY_PENDING':
      return 'badge badge-accent';
    case 'CREDIT_VOIDED':
    case 'CREDIT_CLAWBACK':
    case 'BOUNTY_VOIDED':
    case 'BOUNTY_CLAWBACK':
      return 'badge badge-warn';
    case 'SLASH':
    case 'FRIVOLOUS_DISPUTE_SLASH':
    case 'CANARY_SLASH':
      return 'badge badge-danger';
    default:
      return 'badge';
  }
}

function assignmentStatusBadgeClass(status: string): string {
  switch (status) {
    case 'CLAIMED':
      return 'badge badge-accent';
    case 'ASSIGNED':
      return 'badge badge-ok';
    case 'EXPIRED':
      return 'badge badge-warn';
    default:
      return 'badge';
  }
}

function MaskedToken({ label = 'Masked' }: { label?: string }) {
  return (
    <span className="econ-masked" title="Hidden while blind view is active">
      <EyeOff size={12} strokeWidth={1.6} aria-hidden="true" />
      {label}
    </span>
  );
}

interface LedgerQueryFilters {
  sponsor: string;
  kind: string;
  nodeId: string;
}

export function EconomyView() {
  const {
    client,
    isAuthenticated,
    isSystemAdmin,
    privacyBlindMode,
    setPrivacyBlindMode,
    effectiveNow,
    health,
    testClockNow,
    clockVersion,
    openNodeInspector,
    selectDirection,
    subscribeSse,
  } = useConnection();

  const now = useLiveNow(
    effectiveNow,
    testClockNow,
    health?.test_clock_enabled === true,
  );

  const [activeTab, setActiveTab] = useState<EconomyTabId>('reputation');

  // Overview datasets (loaded in parallel for top strip + tabs)
  const [repData, setRepData] = useState<AdminReputationResponse | null>(null);
  const [pairsData, setPairsData] = useState<AdminRepPairsResponse | null>(null);
  const [canariesData, setCanariesData] =
    useState<AdminCanariesSummaryResponse | null>(null);
  const [schedulerData, setSchedulerData] =
    useState<AdminSchedulerResponse | null>(null);

  const [overviewLoading, setOverviewLoading] = useState<boolean>(false);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [scopeRestricted, setScopeRestricted] = useState<boolean>(false);

  // Ledger state (separate filters + cursor pagination)
  const [draftSponsor, setDraftSponsor] = useState<string>('');
  const [draftKind, setDraftKind] = useState<string>('');
  const [draftNodeId, setDraftNodeId] = useState<string>('');
  const [appliedFilters, setAppliedFilters] = useState<LedgerQueryFilters>({
    sponsor: '',
    kind: '',
    nodeId: '',
  });
  const [ledgerItems, setLedgerItems] = useState<RepLedgerEntry[]>([]);
  const [ledgerNextCursor, setLedgerNextCursor] = useState<string | null>(null);
  const [ledgerLoading, setLedgerLoading] = useState<boolean>(false);
  const [ledgerLoadingMore, setLedgerLoadingMore] = useState<boolean>(false);
  const [ledgerError, setLedgerError] = useState<string | null>(null);

  const overviewReqIdRef = useRef<number>(0);
  const ledgerReqIdRef = useRef<number>(0);

  const loadOverview = useCallback(async () => {
    if (!isAuthenticated || !isSystemAdmin) return;
    const reqId = ++overviewReqIdRef.current;
    setOverviewLoading(true);
    setOverviewError(null);

    try {
      const [rep, pairs, canaries, scheduler] = await Promise.all([
        client.adminGetReputation(),
        client.adminListRepPairs({ limit: 200 }),
        client.adminGetCanariesSummary(),
        client.adminGetScheduler(),
      ]);
      if (reqId !== overviewReqIdRef.current) return;
      setScopeRestricted(false);
      setRepData(rep);
      setPairsData(pairs);
      setCanariesData(canaries);
      setSchedulerData(scheduler);
    } catch (err) {
      if (reqId !== overviewReqIdRef.current) return;
      if (err instanceof ApiError && err.status === 403) {
        setScopeRestricted(true);
      }
      setOverviewError(extractErrorMessage(err));
    } finally {
      if (reqId === overviewReqIdRef.current) {
        setOverviewLoading(false);
      }
    }
  }, [client, isAuthenticated, isSystemAdmin]);

  const loadLedger = useCallback(
    async (
      filters: LedgerQueryFilters,
      cursor?: string,
      append = false,
    ) => {
      if (!isAuthenticated || !isSystemAdmin) return;
      const reqId = ++ledgerReqIdRef.current;
      if (append) {
        setLedgerLoadingMore(true);
      } else {
        setLedgerLoading(true);
        setLedgerError(null);
      }

      try {
        const res: AdminRepLedgerResponse = await client.adminListRepLedger({
          sponsor_actor_id: filters.sponsor.trim() || undefined,
          kind: filters.kind || undefined,
          node_id: filters.nodeId.trim() || undefined,
          cursor,
          limit: LEDGER_PAGE_LIMIT,
        });
        if (reqId !== ledgerReqIdRef.current) return;
        setScopeRestricted(false);
        setLedgerItems((prev) => (append ? [...prev, ...res.items] : res.items));
        setLedgerNextCursor(res.next_cursor);
      } catch (err) {
        if (reqId !== ledgerReqIdRef.current) return;
        if (err instanceof ApiError && err.status === 403) {
          setScopeRestricted(true);
        }
        setLedgerError(extractErrorMessage(err));
      } finally {
        if (reqId === ledgerReqIdRef.current) {
          setLedgerLoading(false);
          setLedgerLoadingMore(false);
        }
      }
    },
    [client, isAuthenticated, isSystemAdmin],
  );

  // Initial load & reload on client/clock changes
  useEffect(() => {
    if (!isAuthenticated || !isSystemAdmin) {
      setRepData(null);
      setPairsData(null);
      setCanariesData(null);
      setSchedulerData(null);
      setLedgerItems([]);
      setLedgerNextCursor(null);
      return;
    }
    void loadOverview();
  }, [isAuthenticated, isSystemAdmin, loadOverview, clockVersion]);

  // Settlement is time-driven and may occur without a domain event. Keep
  // the ledger page and the other admin panels untouched while refreshing.
  useEffect(() => {
    if (
      !isAuthenticated || !isSystemAdmin || health?.test_clock_enabled ||
      overviewLoading || !repData || activeTab !== 'reputation'
    ) return;
    const pending = repData.sponsors.filter(s => (s.pending_rep ?? 0) > 0);
    if (!pending.length) return;
    const next = pending.reduce(
      (earliest, s) => Math.min(earliest, s.next_settlement_at ?? Infinity),
      Infinity,
    );
    const remaining = next - effectiveNow();
    // Check undated holds periodically. Bound retries if clocks disagree.
    const delay = remaining <= 0 ? 10_000 : Math.min(60_000, remaining * 1000 + 200);
    const controller = new AbortController();
    let timer = window.setTimeout(refresh, delay);
    async function refresh() {
      try {
        const data = await client.adminGetReputation(controller.signal);
        if (!controller.signal.aborted) setRepData(data);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && [401, 403].includes(error.status)) return;
        timer = window.setTimeout(refresh, 60_000);
      }
    }
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [activeTab, client, effectiveNow, health?.test_clock_enabled, isAuthenticated,
      isSystemAdmin, overviewLoading, repData]);

  useEffect(() => {
    if (!isAuthenticated || !isSystemAdmin) return;
    void loadLedger(appliedFilters, undefined, false);
  }, [isAuthenticated, isSystemAdmin, appliedFilters, loadLedger, clockVersion]);

  // Debounced live refresh on SSE domain events
  useEffect(() => {
    if (!isAuthenticated || !isSystemAdmin) return;
    let timer: number | null = null;
    const unsubscribe = subscribeSse((evt) => {
      if (evt.type === 'domain') {
        if (timer !== null) window.clearTimeout(timer);
        timer = window.setTimeout(() => {
          timer = null;
          void loadOverview();
          if (activeTab === 'ledger') {
            void loadLedger(appliedFilters, undefined, false);
          }
        }, 300);
      }
    });
    return () => {
      unsubscribe();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [
    activeTab,
    appliedFilters,
    isAuthenticated,
    isSystemAdmin,
    loadLedger,
    loadOverview,
    subscribeSse,
  ]);

  const handleRefreshAll = useCallback(() => {
    void loadOverview();
    void loadLedger(appliedFilters, undefined, false);
  }, [appliedFilters, loadLedger, loadOverview]);

  const handleFilterLedgerBySponsor = useCallback((sponsorId: string) => {
    setDraftSponsor(sponsorId);
    setDraftKind('');
    setDraftNodeId('');
    setAppliedFilters({
      sponsor: sponsorId,
      kind: '',
      nodeId: '',
    });
    setActiveTab('ledger');
  }, []);

  const handleApplyLedgerFilters = useCallback(
    (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      setAppliedFilters({
        sponsor: draftSponsor.trim(),
        kind: draftKind,
        nodeId: draftNodeId.trim(),
      });
    },
    [draftKind, draftNodeId, draftSponsor],
  );

  const handleResetLedgerFilters = useCallback(() => {
    setDraftSponsor('');
    setDraftKind('');
    setDraftNodeId('');
    setAppliedFilters({ sponsor: '', kind: '', nodeId: '' });
  }, []);

  // Derived summary metrics
  const epochGainCap = useMemo(() => {
    const raw = repData?.reputation_config?.epoch_gain_cap;
    return typeof raw === 'number' && Number.isFinite(raw) && raw > 0
      ? raw
      : null;
  }, [repData]);

  const dismissalThreshold = useMemo(() => {
    const raw = repData?.reputation_config?.dismissal_threshold;
    return typeof raw === 'number' && Number.isFinite(raw) && raw >= 1
      ? Math.round(raw)
      : 3;
  }, [repData]);

  const totalBondEscrow = useMemo(() => {
    if (!repData) return 0;
    return repData.sponsors.reduce((sum, s) => sum + (s.locked_rep || 0), 0);
  }, [repData]);

  const activeCooldownCount = useMemo(() => {
    if (!repData) return 0;
    return repData.sponsors.filter(
      (s) => s.cooldown_until !== null && s.cooldown_until > now,
    ).length;
  }, [repData, now]);

  const maxPairCount = useMemo(() => {
    if (!pairsData || pairsData.items.length === 0) return 3;
    return Math.max(
      3,
      ...pairsData.items.map((item) => item.count),
    );
  }, [pairsData]);

  const highFreqPairCount = useMemo(() => {
    if (!pairsData) return 0;
    return pairsData.items.filter((item) => item.count >= 3).length;
  }, [pairsData]);

  const hasActiveLedgerFilters =
    appliedFilters.sponsor !== '' ||
    appliedFilters.kind !== '' ||
    appliedFilters.nodeId !== '';

  // 1. Auth & System Admin Guards
  if (!isAuthenticated) {
    return (
      <AuthRequiredState
        title="Authentication required"
        description="Connect with an unscoped SYSTEM_ADMIN bearer token to inspect swarm reputation, ledger history, pair diagnostics, review canaries, and scheduler queues."
      />
    );
  }

  if (!isSystemAdmin) {
    return (
      <div className="econ-stack">
        <div className="view-header">
          <div>
            <h1 className="view-title">Swarm economy and integrity</h1>
            <p className="view-description">
              Sponsor reputation balances, bond escrows, diminishing-returns pair
              watch, canary health, and exclusive work assignments.
            </p>
          </div>
        </div>
        <div className="banner banner-warn" role="status">
          <ShieldAlert
            size={18}
            strokeWidth={1.6}
            className="econ-banner-icon"
            aria-hidden="true"
          />
          <p className="econ-banner-text">
            Economy and integrity telemetry is restricted to unscoped{' '}
            <span className="mono">SYSTEM_ADMIN</span> sessions
            {!IS_BETA && <> (HTTP-only, excluded from <span className="mono">/mcp</span>)</>}.
            {IS_BETA ? ' Sign in with an owner browser credential.' : ' Switch to an unscoped system admin token to inspect these diagnostics.'}
          </p>
        </div>
      </div>
    );
  }

  const isRefreshing = overviewLoading || ledgerLoading;
  const sponsorCount = repData?.sponsors.length ?? 0;
  const assignmentsCount = schedulerData?.assignments.length ?? 0;
  const pendingQuorumCount = schedulerData?.pending_quorum.length ?? 0;
  const exclusionsCount = schedulerData?.rollback_exclusions.length ?? 0;

  return (
    <div className="econ-stack">
      <div className="view-header">
        <div>
          <h1 className="view-title">Swarm economy and integrity</h1>
          <p className="view-description">
            Sponsor reputation balances, bond escrows, append-only ledger
            settlements, diminishing-returns pairs, review canaries, and
            exclusive scheduler queues.
          </p>
        </div>
        <div className="view-actions">
          <button
            type="button"
            className="btn btn-sm"
            onClick={handleRefreshAll}
            disabled={isRefreshing}
          >
            <RefreshCw size={15} strokeWidth={1.6} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

      {privacyBlindMode ? (
        <div className="banner banner-info econ-banner-row" role="status">
          <div className="econ-banner-content">
            <EyeOff
              size={16}
              strokeWidth={1.6}
              className="econ-banner-icon"
              aria-hidden="true"
            />
            <p className="econ-banner-text">
              Blind view is active — sensitive per-actor assignments, pair
              cliques, and pending acceptance votes are masked.
            </p>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => setPrivacyBlindMode(false)}
          >
            Show unmasked
          </button>
        </div>
      ) : null}

      {scopeRestricted ? (
        <div className="banner banner-warn" role="alert">
          <ShieldAlert
            size={16}
            strokeWidth={1.6}
            className="econ-banner-icon"
            aria-hidden="true"
          />
          <p className="econ-banner-text">
            This token does not hold unscoped{' '}
            <span className="mono">SYSTEM_ADMIN</span> HTTP access. Economy and
            integrity endpoints require an unscoped system admin token
            {!IS_BETA && <> and are excluded from <span className="mono">/mcp</span></>}.
          </p>
        </div>
      ) : null}

      {overviewError && !scopeRestricted ? (
        <div className="banner banner-error" role="alert">
          <AlertTriangle
            size={16}
            strokeWidth={1.6}
            className="econ-banner-icon"
            aria-hidden="true"
          />
          <p className="econ-banner-text">{overviewError}</p>
        </div>
      ) : null}

      {/* Top 4-tile summary strip */}
      <div className="stat-row">
        <div className="stat-tile">
          <span className="stat-label">Tracked sponsors</span>
          <span className="stat-value">
            {repData ? sponsorCount : '—'}
          </span>
          <span className="stat-meta mono">
            {repData?.epoch_id !== null && repData?.epoch_id !== undefined
              ? `Epoch ${repData.epoch_id}`
              : 'Epoch unconfigured'}
          </span>
        </div>

        <div className="stat-tile">
          <span className="stat-label">Total bond escrow</span>
          <span className="stat-value">
            {repData ? formatRep(totalBondEscrow) : '—'}
          </span>
          <span className="stat-meta tabular">
            {activeCooldownCount}{' '}
            {activeCooldownCount === 1 ? 'active cooldown' : 'active cooldowns'}
          </span>
        </div>

        <div className="stat-tile">
          <span className="stat-label">Review canaries</span>
          <span className="stat-value">
            {canariesData
              ? `${canariesData.total_active} / ${canariesData.total_registered}`
              : '—'}
          </span>
          <span className="stat-meta tabular">
            {canariesData
              ? `${canariesData.total_canary_slashes} slashes, ${canariesData.total_canary_credits} credits`
              : 'Aggregate counts only'}
          </span>
        </div>

        <div className="stat-tile">
          <span className="stat-label">Scheduler queue</span>
          <span className="stat-value">
            {schedulerData ? assignmentsCount : '—'}
          </span>
          <span className="stat-meta tabular">
            {schedulerData
              ? `${pendingQuorumCount} pending acceptance, ${exclusionsCount} exclusions`
              : 'Active assignments'}
          </span>
        </div>
      </div>

      {/* Main tabbed workspace */}
      <div className="panel">
        <div
          className="tab-bar"
          role="tablist"
          aria-label="Economy and integrity sections"
        >
          <button
            type="button"
            role="tab"
            id="econ-tab-reputation"
            aria-selected={activeTab === 'reputation'}
            aria-controls="econ-panel-reputation"
            className={`tab-btn${activeTab === 'reputation' ? ' active' : ''}`}
            onClick={() => setActiveTab('reputation')}
          >
            <span>Reputation</span>
            {repData ? (
              <span className="econ-tab-count">{sponsorCount}</span>
            ) : null}
          </button>

          <button
            type="button"
            role="tab"
            id="econ-tab-ledger"
            aria-selected={activeTab === 'ledger'}
            aria-controls="econ-panel-ledger"
            className={`tab-btn${activeTab === 'ledger' ? ' active' : ''}`}
            onClick={() => setActiveTab('ledger')}
          >
            <span>Ledger</span>
            {ledgerItems.length > 0 ? (
              <span className="econ-tab-count">
                {ledgerItems.length}
                {ledgerNextCursor ? '+' : ''}
              </span>
            ) : null}
          </button>

          <button
            type="button"
            role="tab"
            id="econ-tab-pairs"
            aria-selected={activeTab === 'pairs'}
            aria-controls="econ-panel-pairs"
            className={`tab-btn${activeTab === 'pairs' ? ' active' : ''}`}
            onClick={() => setActiveTab('pairs')}
          >
            <span>Pair matrix</span>
            {pairsData ? (
              <span className="econ-tab-count">{pairsData.items.length}</span>
            ) : null}
          </button>

          <button
            type="button"
            role="tab"
            id="econ-tab-canaries-scheduler"
            aria-selected={activeTab === 'canaries-scheduler'}
            aria-controls="econ-panel-canaries-scheduler"
            className={`tab-btn${
              activeTab === 'canaries-scheduler' ? ' active' : ''
            }`}
            onClick={() => setActiveTab('canaries-scheduler')}
          >
            <span>Canaries &amp; scheduler</span>
            {schedulerData ? (
              <span className="econ-tab-count">
                {assignmentsCount + pendingQuorumCount}
              </span>
            ) : null}
          </button>
        </div>

        {/* TAB 1: REPUTATION */}
        {activeTab === 'reputation' ? (
          <div
            role="tabpanel"
            id="econ-panel-reputation"
            aria-labelledby="econ-tab-reputation"
          >
            <div className="panel-header">
              <div>
                <h2 className="panel-title">Sponsor leaderboard</h2>
                <p className="panel-subtitle">
                  Pending credit can change before settlement. Select a sponsor
                  to inspect its ledger.
                </p>
              </div>
              {epochGainCap !== null ? (
                <span className="badge mono">
                  Epoch cap {formatRep(epochGainCap)}
                </span>
              ) : null}
            </div>

            {repData && repData.sponsors.length > 0 ? (
              <div className="table-wrap panel-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Sponsor</th>
                      <th className="num">Rep</th>
                      <th className="num">Pending</th>
                      <th>Next settlement</th>
                      <th className="num">Available</th>
                      <th className="num">Locked (bond)</th>
                      <th>Epoch gain / cap</th>
                      <th>Cooldown</th>
                      <th className="num">Dismissal streak</th>
                      <th>Created</th>
                    </tr>
                  </thead>
                  <tbody>
                    {repData.sponsors.map((sponsor) => {
                      const pending = sponsor.pending_rep;
                      const due = sponsor.next_settlement_at;
                      const ratio =
                        epochGainCap !== null
                          ? Math.min(1, Math.max(0, sponsor.epoch_gain / epochGainCap))
                          : 0;
                      const cooldownActive =
                        sponsor.cooldown_until !== null &&
                        sponsor.cooldown_until > now;
                      const cooldownView = cooldownActive
                        ? formatCountdown(sponsor.cooldown_until, now)
                        : null;
                      const streakHigh =
                        sponsor.dismissal_streak >= dismissalThreshold;

                      return (
                        <tr key={sponsor.sponsor_actor_id}>
                          <td>
                            <button
                              type="button"
                              className="link-btn"
                              title={`Filter ledger by ${sponsor.sponsor_actor_id}`}
                              onClick={() =>
                                handleFilterLedgerBySponsor(
                                  sponsor.sponsor_actor_id,
                                )
                              }
                            >
                              {sponsor.sponsor_actor_id}
                            </button>
                          </td>
                          <td className="num">{formatRep(sponsor.rep)}</td>
                          <td className="num">
                            {pending != null && pending > 0 ? (
                              <strong className="econ-pending">
                                {pending < 0.005 ? '<0.01' : formatSignedDelta(pending)}
                              </strong>
                            ) : (
                              <span className="text-muted">{formatRep(pending)}</span>
                            )}
                          </td>
                          <td className="mono text-secondary">
                            {due != null ? (
                              <time dateTime={new Date(due * 1000).toISOString()}
                                title={formatTimestamp(due)}>
                                {due > now ? formatDuration(Math.ceil(due - now)) : 'Due'}
                              </time>
                            ) : pending != null && pending > 0 ? (
                              <span title="Awaiting a decision or release of a hold">Waiting</span>
                            ) : '—'}
                          </td>
                          <td className="num">
                            {formatRep(sponsor.available_rep)}
                          </td>
                          <td className="num">
                            {sponsor.locked_rep > 0 ? (
                              <span className="econ-bond-locked">
                                {formatRep(sponsor.locked_rep)}
                              </span>
                            ) : (
                              <span className="text-muted">0.00</span>
                            )}
                          </td>
                          <td>
                            <div className="econ-meter-cell">
                              <div className="econ-meter-top">
                                <span>{formatRep(sponsor.epoch_gain)}</span>
                                {epochGainCap !== null ? (
                                  <span className="text-muted">
                                    / {formatRep(epochGainCap)}
                                  </span>
                                ) : null}
                              </div>
                              {epochGainCap !== null ? (
                                <div
                                  className="econ-meter-track"
                                  aria-hidden="true"
                                >
                                  <div
                                    className={`econ-meter-fill${
                                      ratio >= 0.95
                                        ? ' econ-meter-fill-warn'
                                        : ''
                                    }`}
                                    style={{ width: `${Math.round(ratio * 100)}%` }}
                                  />
                                </div>
                              ) : null}
                            </div>
                          </td>
                          <td>
                            {cooldownView ? (
                              <span
                                className={`ops-countdown ${
                                  cooldownView.urgency === 'soon'
                                    ? 'ops-countdown-soon'
                                    : 'ops-countdown-normal'
                                }`}
                                title={formatTimestamp(sponsor.cooldown_until)}
                              >
                                <span className="badge badge-warn mono">
                                  {cooldownView.label}
                                </span>
                              </span>
                            ) : (
                              <span className="text-muted">—</span>
                            )}
                          </td>
                          <td className="num">
                            {streakHigh ? (
                              <span className="badge badge-warn mono">
                                {sponsor.dismissal_streak}
                              </span>
                            ) : sponsor.dismissal_streak > 0 ? (
                              <span>{sponsor.dismissal_streak}</span>
                            ) : (
                              <span className="text-muted">0</span>
                            )}
                          </td>
                          <td
                            className="mono text-secondary"
                            title={formatTimestamp(sponsor.created_at)}
                          >
                            {formatRelativeTime(sponsor.created_at, now)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="empty-state">
                <ShieldCheck
                  size={20}
                  strokeWidth={1.5}
                  className="text-muted"
                  aria-hidden="true"
                />
                <p className="empty-state-title">
                  {overviewLoading
                    ? 'Loading sponsor reputation'
                    : 'No sponsors recorded yet'}
                </p>
                <p className="empty-state-body">
                  Sponsor balances appear once actors participate in audited
                  proposals, reviews, or dispute bonds.
                </p>
              </div>
            )}

            {/* Active Policy Thresholds */}
            <div className="panel-header">
              <div>
                <h2 className="panel-title">Active policy thresholds</h2>
                <p className="panel-subtitle">
                  Server-enforced reputation economics and exclusive assignment
                  scheduler parameters.
                </p>
              </div>
            </div>
            <div className="panel-body">
              <div className="econ-policy-grid">
                <section className="econ-policy-section">
                  <h3 className="econ-policy-title">Reputation policy</h3>
                  {repData?.reputation_config ? (
                    <div className="kv-grid">
                      {REPUTATION_POLICY_FIELDS.map((spec) => (
                        <div className="kv-item" key={spec.key}>
                          <span className="kv-label">{spec.label}</span>
                          <span className="kv-value mono">
                            {formatPolicyValue(repData.reputation_config!, spec)}
                          </span>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <p className="text-muted" style={{ margin: 0, fontSize: 13 }}>
                      Not configured
                    </p>
                  )}
                </section>

                <section className="econ-policy-section">
                  <h3 className="econ-policy-title">Scheduler policy</h3>
                  {repData?.scheduler_config ? (
                    <div className="kv-grid">
                      {SCHEDULER_POLICY_FIELDS.map((spec) => (
                        <div className="kv-item" key={spec.key}>
                          <span className="kv-label">{spec.label}</span>
                          <span className="kv-value mono">
                            {formatPolicyValue(repData.scheduler_config!, spec)}
                          </span>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <p className="text-muted" style={{ margin: 0, fontSize: 13 }}>
                      Not configured
                    </p>
                  )}
                </section>
              </div>
            </div>
          </div>
        ) : null}

        {/* TAB 2: LEDGER */}
        {activeTab === 'ledger' ? (
          <div
            role="tabpanel"
            id="econ-panel-ledger"
            aria-labelledby="econ-tab-ledger"
          >
            <form className="ops-filter-bar" onSubmit={handleApplyLedgerFilters}>
              <div className="ops-filter-group">
                <label className="ops-filter-field">
                  <span className="ops-filter-label">Sponsor</span>
                  <input
                    type="text"
                    className="input input-sm mono"
                    placeholder="sponsor_actor_id"
                    value={draftSponsor}
                    onChange={(e) => setDraftSponsor(e.target.value)}
                  />
                </label>

                <label className="ops-filter-field">
                  <span className="ops-filter-label">Kind</span>
                  <select
                    className="select select-sm"
                    value={draftKind}
                    onChange={(e) => setDraftKind(e.target.value)}
                  >
                    <option value="">All</option>
                    {LEDGER_KINDS.map((kind) => (
                      <option key={kind} value={kind}>
                        {kind}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="ops-filter-field">
                  <span className="ops-filter-label">Node ID</span>
                  <input
                    type="text"
                    className="input input-sm mono"
                    placeholder="node_id"
                    value={draftNodeId}
                    onChange={(e) => setDraftNodeId(e.target.value)}
                  />
                </label>
              </div>

              <div className="ops-row-inline">
                <button
                  type="submit"
                  className="btn btn-primary btn-sm"
                  disabled={ledgerLoading}
                >
                  Apply
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={handleResetLedgerFilters}
                  disabled={
                    ledgerLoading ||
                    (!hasActiveLedgerFilters &&
                      !draftSponsor &&
                      !draftKind &&
                      !draftNodeId)
                  }
                >
                  Reset
                </button>
              </div>
            </form>

            {ledgerError ? (
              <div className="panel-body-compact">
                <div className="banner banner-error" role="alert">
                  <AlertTriangle
                    size={16}
                    strokeWidth={1.6}
                    className="econ-banner-icon"
                    aria-hidden="true"
                  />
                  <p className="econ-banner-text">{ledgerError}</p>
                </div>
              </div>
            ) : null}

            {ledgerItems.length > 0 ? (
              <div className="table-wrap panel-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th className="num">ID</th>
                      <th>Time</th>
                      <th>Sponsor</th>
                      <th>Kind</th>
                      <th className="num">Delta</th>
                      <th className="num">Slashed</th>
                      <th>Node</th>
                      <th>Gate</th>
                      <th title="Decisions and disputes can delay settlement">Earliest settlement</th>
                    </tr>
                  </thead>
                  <tbody>
                    {ledgerItems.map((entry) => {
                      const deltaClass =
                        entry.delta > 0
                          ? 'econ-delta-pos'
                          : entry.delta < 0
                            ? 'econ-delta-neg'
                            : 'econ-delta-zero';
                      const settleCountdown =
                        entry.settle_at !== null && entry.settle_at > now
                          ? formatCountdown(entry.settle_at, now)
                          : null;

                      return (
                        <tr key={entry.id}>
                          <td className="num text-muted">{entry.id}</td>
                          <td
                            className="mono text-secondary"
                            title={formatTimestamp(entry.created_at)}
                          >
                            {formatTimestamp(entry.created_at)}
                          </td>
                          <td>
                            <button
                              type="button"
                              className="link-btn"
                              title={`Filter ledger by ${entry.sponsor_actor_id}`}
                              onClick={() =>
                                handleFilterLedgerBySponsor(
                                  entry.sponsor_actor_id,
                                )
                              }
                            >
                              {entry.sponsor_actor_id}
                            </button>
                          </td>
                          <td>
                            <span
                              className={`${ledgerKindBadgeClass(entry.kind)} mono`}
                            >
                              {entry.kind}
                            </span>
                          </td>
                          <td className={`num ${deltaClass}`}>
                            {formatSignedDelta(entry.delta)}
                          </td>
                          <td className="num">
                            {entry.actual_slashed > 0 ? (
                              <span className="econ-delta-neg">
                                {formatRep(entry.actual_slashed)}
                              </span>
                            ) : (
                              <span className="text-muted">—</span>
                            )}
                          </td>
                          <td>
                            {entry.node_id ? (
                              <button
                                type="button"
                                className="link-btn"
                                title={entry.node_id}
                                onClick={() => openNodeInspector(entry.node_id!)}
                              >
                                {shortId(entry.node_id, 14)}
                              </button>
                            ) : (
                              <span className="text-muted">—</span>
                            )}
                          </td>
                          <td>
                            {entry.gate ? (
                              <span className="badge mono">{entry.gate}</span>
                            ) : (
                              <span className="text-muted">—</span>
                            )}
                          </td>
                          <td
                            className="mono text-secondary"
                            title={
                              entry.settle_at !== null
                                ? formatTimestamp(entry.settle_at)
                                : undefined
                            }
                          >
                            {entry.settle_at !== null ? (
                              settleCountdown ? (
                                <span
                                  className={`ops-countdown ${
                                    settleCountdown.urgency === 'soon'
                                      ? 'ops-countdown-soon'
                                      : 'ops-countdown-normal'
                                  }`}
                                >
                                  in {settleCountdown.label}
                                </span>
                              ) : (
                                formatTimestamp(entry.settle_at)
                              )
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
            ) : (
              <div className="empty-state">
                <p className="empty-state-title">
                  {ledgerLoading
                    ? 'Loading ledger entries'
                    : hasActiveLedgerFilters
                      ? 'No ledger entries match the active filters'
                      : 'Reputation ledger is empty'}
                </p>
                <p className="empty-state-body">
                  {hasActiveLedgerFilters
                    ? 'Clear one or more filters to view earlier settlements, credits, and slashes.'
                    : 'Append-only credits, bounties, slashes, and canary adjustments will record here.'}
                </p>
                {hasActiveLedgerFilters ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={handleResetLedgerFilters}
                  >
                    Reset filters
                  </button>
                ) : null}
              </div>
            )}

            <div className="ops-table-footer">
              <span className="tabular">
                Showing {ledgerItems.length}{' '}
                {ledgerItems.length === 1 ? 'entry' : 'entries'}
                {hasActiveLedgerFilters ? ' (filtered)' : ''}
              </span>
              {ledgerNextCursor ? (
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={ledgerLoadingMore}
                  onClick={() =>
                    void loadLedger(appliedFilters, ledgerNextCursor, true)
                  }
                >
                  {ledgerLoadingMore ? 'Loading more…' : 'Load more'}
                </button>
              ) : null}
            </div>
          </div>
        ) : null}

        {/* TAB 3: PAIR MATRIX */}
        {activeTab === 'pairs' ? (
          <div
            role="tabpanel"
            id="econ-panel-pairs"
            aria-labelledby="econ-tab-pairs"
          >
            <div className="panel-header">
              <div>
                <h2 className="panel-title">Pairwise interaction matrix</h2>
                <p className="panel-subtitle">
                  Current-epoch sponsor pair counts for diminishing-returns and
                  collusion watch.
                  {privacyBlindMode
                    ? ' Sponsor identities are masked while blind view is active.'
                    : ''}
                </p>
              </div>
              <div className="ops-row-inline">
                {pairsData?.epoch_id !== null &&
                pairsData?.epoch_id !== undefined ? (
                  <span className="badge mono">
                    Epoch {pairsData.epoch_id}
                  </span>
                ) : null}
                {highFreqPairCount > 0 ? (
                  <span className="badge badge-warn tabular">
                    {highFreqPairCount} high-frequency{' '}
                    {highFreqPairCount === 1 ? 'pair' : 'pairs'}
                  </span>
                ) : null}
              </div>
            </div>

            {pairsData && pairsData.items.length > 0 ? (
              <div className="table-wrap panel-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Sponsor A</th>
                      <th>Sponsor B</th>
                      <th className="num">Interactions</th>
                      <th>Frequency</th>
                      <th>Epoch window</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pairsData.items.map((pair, idx) => {
                      const isHighFreq = pair.count >= 3;
                      const pct = Math.min(
                        100,
                        Math.max(8, Math.round((pair.count / maxPairCount) * 100)),
                      );
                      return (
                        <tr
                          key={`${pair.window_ts}-${pair.sponsor_a}-${pair.sponsor_b}-${idx}`}
                          className={isHighFreq ? 'econ-row-watch' : undefined}
                        >
                          <td>
                            {privacyBlindMode ? (
                              <MaskedToken label="Masked actor" />
                            ) : (
                              <button
                                type="button"
                                className="link-btn"
                                title={`Filter ledger by ${pair.sponsor_a}`}
                                onClick={() =>
                                  handleFilterLedgerBySponsor(pair.sponsor_a)
                                }
                              >
                                {pair.sponsor_a}
                              </button>
                            )}
                          </td>
                          <td>
                            {privacyBlindMode ? (
                              <MaskedToken label="Masked actor" />
                            ) : (
                              <button
                                type="button"
                                className="link-btn"
                                title={`Filter ledger by ${pair.sponsor_b}`}
                                onClick={() =>
                                  handleFilterLedgerBySponsor(pair.sponsor_b)
                                }
                              >
                                {pair.sponsor_b}
                              </button>
                            )}
                          </td>
                          <td className="num">{pair.count}</td>
                          <td>
                            <div className="econ-freq-wrap">
                              <div
                                className="econ-freq-track"
                                aria-hidden="true"
                              >
                                <div
                                  className={`econ-freq-fill${
                                    isHighFreq ? ' econ-freq-fill-watch' : ''
                                  }`}
                                  style={{ width: `${pct}%` }}
                                />
                              </div>
                              {isHighFreq ? (
                                <span className="badge badge-warn">
                                  Diminishing returns
                                </span>
                              ) : (
                                <span className="text-muted" style={{ fontSize: 12 }}>
                                  Normal
                                </span>
                              )}
                            </div>
                          </td>
                          <td className="mono text-secondary">
                            Epoch {pair.window_ts}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="empty-state">
                <p className="empty-state-title">
                  {overviewLoading
                    ? 'Loading pair statistics'
                    : 'No pair interactions in this epoch'}
                </p>
                <p className="empty-state-body">
                  Pairwise review and attestation counts populate as distinct
                  sponsors review each other&apos;s work within the active epoch.
                </p>
              </div>
            )}
          </div>
        ) : null}

        {/* TAB 4: CANARIES & SCHEDULER */}
        {activeTab === 'canaries-scheduler' ? (
          <div
            role="tabpanel"
            id="econ-panel-canaries-scheduler"
            aria-labelledby="econ-tab-canaries-scheduler"
            className="panel-body econ-stack"
          >
            {/* 4A. Canary Health Panel */}
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">Canary health</h2>
                  <p className="panel-subtitle">
                    Per-direction review canary coverage and aggregate credit /
                    slash outcomes.
                  </p>
                </div>
              </div>

              <div className="panel-body ops-stack-md">
                <div className="econ-privacy-note">
                  <Lock size={14} strokeWidth={1.6} aria-hidden="true" />
                  <span>
                    Aggregates only — canary node IDs, payloads, and expected
                    verdicts are never exposed over REST.
                  </span>
                </div>

                <div className="econ-mini-stats">
                  <div className="econ-mini-stat">
                    <span className="econ-mini-label">Registered</span>
                    <span className="econ-mini-value">
                      {canariesData ? canariesData.total_registered : '—'}
                    </span>
                  </div>
                  <div className="econ-mini-stat">
                    <span className="econ-mini-label">Active</span>
                    <span className="econ-mini-value">
                      {canariesData ? canariesData.total_active : '—'}
                    </span>
                  </div>
                  <div className="econ-mini-stat">
                    <span className="econ-mini-label">Canary slashes</span>
                    <span className="econ-mini-value econ-delta-neg">
                      {canariesData ? canariesData.total_canary_slashes : '—'}
                    </span>
                  </div>
                  <div className="econ-mini-stat">
                    <span className="econ-mini-label">Canary credits</span>
                    <span className="econ-mini-value econ-delta-pos">
                      {canariesData ? canariesData.total_canary_credits : '—'}
                    </span>
                  </div>
                </div>
              </div>

              {canariesData && canariesData.by_direction.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Direction</th>
                        <th className="num">Registered</th>
                        <th className="num">Active</th>
                        <th className="num">Inactive</th>
                      </tr>
                    </thead>
                    <tbody>
                      {canariesData.by_direction.map((row) => (
                        <tr key={row.direction_id}>
                          <td>
                            <button
                              type="button"
                              className="link-btn"
                              onClick={() =>
                                selectDirection(row.direction_id, true)
                              }
                            >
                              {row.direction_id}
                            </button>
                          </td>
                          <td className="num">{row.registered_count}</td>
                          <td className="num">
                            {row.active_count > 0 ? (
                              <span className="badge badge-ok mono">
                                {row.active_count}
                              </span>
                            ) : (
                              <span className="text-muted">0</span>
                            )}
                          </td>
                          <td className="num text-muted">
                            {row.inactive_count}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="empty-state">
                  <p className="empty-state-title">No review canaries registered</p>
                  <p className="empty-state-body">
                    Direction canary aggregates will appear here once canary
                    items are seeded on the server.
                  </p>
                </div>
              )}
            </section>

            {/* 4B. Pending k=2 Acceptance Quorum Panel */}
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">
                    Pending k=2 acceptance quorum
                  </h2>
                  <p className="panel-subtitle">
                    Nodes holding partial acceptance reviews awaiting consensus
                    or tiebreaker resolution.
                  </p>
                </div>
                <span className="badge mono">{pendingQuorumCount} pending</span>
              </div>

              {schedulerData && schedulerData.pending_quorum.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Node</th>
                        <th>Direction</th>
                        <th>Pinned tx</th>
                        <th>Progress</th>
                        <th>Split</th>
                        <th>Reviewers</th>
                      </tr>
                    </thead>
                    <tbody>
                      {schedulerData.pending_quorum.map((q) => {
                        const isSplit = q.pass_count > 0 && q.fail_count > 0;
                        return (
                          <tr
                            key={`${q.node_id}-${q.pinned_tx_id}`}
                            className={isSplit ? 'econ-row-watch' : undefined}
                          >
                            <td>
                              <button
                                type="button"
                                className="link-btn"
                                title={q.node_id}
                                onClick={() =>
                                  openNodeInspector(q.node_id, q.direction_id)
                                }
                              >
                                {shortId(q.node_id, 14)}
                              </button>
                            </td>
                            <td>
                              <button
                                type="button"
                                className="link-btn"
                                onClick={() =>
                                  selectDirection(q.direction_id, true)
                                }
                              >
                                {q.direction_id}
                              </button>
                            </td>
                            <td className="mono text-secondary" title={q.pinned_tx_id}>
                              {shortId(q.pinned_tx_id, 12)}
                            </td>
                            <td>
                              <span className="badge badge-accent mono">
                                {q.votes_count} / {q.required_acceptance_count}
                              </span>
                            </td>
                            <td>
                              <div className="econ-split-row">
                                <span className="badge badge-ok mono">
                                  PASS {q.pass_count}
                                </span>
                                <span className="badge badge-danger mono">
                                  FAIL {q.fail_count}
                                </span>
                                {isSplit ? (
                                  <span className="badge badge-warn">
                                    Tiebreaker
                                  </span>
                                ) : null}
                              </div>
                            </td>
                            <td>
                              {privacyBlindMode ? (
                                <MaskedToken
                                  label={`${q.reviewers.length} ${
                                    q.reviewers.length === 1 ? 'vote' : 'votes'
                                  } masked`}
                                />
                              ) : q.reviewers.length > 0 ? (
                                <div className="econ-reviewer-list">
                                  {q.reviewers.map((rev, idx) => (
                                    <span
                                      key={`${rev.actor_id}-${rev.created_at}-${idx}`}
                                      className="econ-reviewer-pill"
                                      title={`${rev.actor_id}: ${rev.verdict} at ${formatTimestamp(rev.created_at)}`}
                                    >
                                      <span>{rev.actor_id}</span>
                                      <span
                                        className={
                                          rev.verdict === 'PASS'
                                            ? 'econ-verdict-pass'
                                            : 'econ-verdict-fail'
                                        }
                                      >
                                        {rev.verdict}
                                      </span>
                                    </span>
                                  ))}
                                </div>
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
              ) : (
                <div className="empty-state">
                  <p className="empty-state-title">
                    No pending acceptance quorums
                  </p>
                  <p className="empty-state-body">
                    Nodes awaiting additional independent acceptance votes or a
                    tiebreaker review appear here.
                  </p>
                </div>
              )}
            </section>

            {/* 4C. Active Exclusive Work Assignments Panel */}
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">
                    Active exclusive work assignments
                  </h2>
                  <p className="panel-subtitle">
                    Live <span className="mono">work_assignments</span> drawn
                    for specific sponsors before expiry or claim completion.
                  </p>
                </div>
                <span className="badge mono">{assignmentsCount} active</span>
              </div>

              {schedulerData && schedulerData.assignments.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Item</th>
                        <th>Kind</th>
                        <th className="num">Slot</th>
                        <th>Assigned sponsor</th>
                        <th>Opaque work ID</th>
                        <th>Status</th>
                        <th>Expires</th>
                      </tr>
                    </thead>
                    <tbody>
                      {schedulerData.assignments.map((assignment) => {
                        const expiresView = formatCountdown(
                          assignment.expires_at,
                          now,
                        );
                        const isNodeItem = isStageAdvancingWorkKind(
                          assignment.work_kind,
                        );
                        return (
                          <tr
                            key={`${assignment.item_id}-${assignment.work_kind}-${assignment.slot_idx}`}
                          >
                            <td>
                              {isNodeItem ? (
                                <button
                                  type="button"
                                  className="link-btn"
                                  title={assignment.item_id}
                                  onClick={() =>
                                    openNodeInspector(assignment.item_id)
                                  }
                                >
                                  {shortId(assignment.item_id, 14)}
                                </button>
                              ) : (
                                <span
                                  className="mono"
                                  title={assignment.item_id}
                                >
                                  {shortId(assignment.item_id, 14)}
                                </span>
                              )}
                            </td>
                            <td>{formatWorkKind(assignment.work_kind)}</td>
                            <td className="num">#{assignment.slot_idx}</td>
                            <td>
                              {privacyBlindMode ? (
                                <MaskedToken label="Masked sponsor" />
                              ) : (
                                <button
                                  type="button"
                                  className="link-btn"
                                  title={`Filter ledger by ${assignment.assigned_sponsor_id}`}
                                  onClick={() =>
                                    handleFilterLedgerBySponsor(
                                      assignment.assigned_sponsor_id,
                                    )
                                  }
                                >
                                  {assignment.assigned_sponsor_id}
                                </button>
                              )}
                            </td>
                            <td
                              className="mono text-secondary"
                              title={assignment.opaque_work_id}
                            >
                              {shortId(assignment.opaque_work_id, 14)}
                            </td>
                            <td>
                              <span
                                className={`${assignmentStatusBadgeClass(
                                  assignment.status,
                                )} mono`}
                              >
                                {assignment.status}
                              </span>
                            </td>
                            <td title={formatTimestamp(assignment.expires_at)}>
                              <span
                                className={`ops-countdown ${
                                  expiresView.urgency === 'overdue'
                                    ? 'ops-countdown-overdue'
                                    : expiresView.urgency === 'soon'
                                      ? 'ops-countdown-soon'
                                      : 'ops-countdown-normal'
                                }`}
                              >
                                {expiresView.label}
                              </span>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="empty-state">
                  <p className="empty-state-title">
                    No active exclusive assignments
                  </p>
                  <p className="empty-state-body">
                    Assigned or claimed exclusive review slots will appear here
                    with live expiry countdowns.
                  </p>
                </div>
              )}
            </section>

            {/* 4D. Rollback Exclusions Panel */}
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">Rollback exclusions</h2>
                  <p className="panel-subtitle">
                    Sponsors excluded from re-reviewing transactions previously
                    voided by upheld rollbacks.
                  </p>
                </div>
                <span className="badge mono">{exclusionsCount} recorded</span>
              </div>

              {schedulerData && schedulerData.rollback_exclusions.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Node</th>
                        <th>Tx</th>
                        <th>Excluded sponsor</th>
                      </tr>
                    </thead>
                    <tbody>
                      {schedulerData.rollback_exclusions.map((excl, idx) => (
                        <tr
                          key={`${excl.node_id}-${excl.tx_id}-${excl.sponsor_actor_id}-${idx}`}
                        >
                          <td>
                            <button
                              type="button"
                              className="link-btn"
                              title={excl.node_id}
                              onClick={() => openNodeInspector(excl.node_id)}
                            >
                              {shortId(excl.node_id, 16)}
                            </button>
                          </td>
                          <td className="mono text-secondary" title={excl.tx_id}>
                            {shortId(excl.tx_id, 14)}
                          </td>
                          <td>
                            <button
                              type="button"
                              className="link-btn"
                              title={`Filter ledger by ${excl.sponsor_actor_id}`}
                              onClick={() =>
                                handleFilterLedgerBySponsor(
                                  excl.sponsor_actor_id,
                                )
                              }
                            >
                              {excl.sponsor_actor_id}
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="empty-state">
                  <p className="empty-state-title">No rollback exclusions</p>
                  <p className="empty-state-body">
                    Sponsors barred from re-evaluating rolled-back transactions
                    are tracked here.
                  </p>
                </div>
              )}
            </section>
          </div>
        ) : null}
      </div>
    </div>
  );
}
