import { Fragment, useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import { RefreshCw } from 'lucide-react';
import { ApiError, type PersonalToken } from '../api/client';
import { inviteLink, IS_BETA } from '../beta';
import type {
  AdminInviteListResponse,
  AdminInviteSummary,
  AdminInviteStatus,
  AdminUserListResponse,
} from '../api/types';
import {
  extractErrorMessage,
  formatTimestamp,
  useLiveNow,
} from '../components/ops/format';
import { useConnection } from '../state/connection';
import { formatBytes } from '../components/graph/formatters';
import { CopyValue } from './JoinView';
import { BetaAgentSetup } from './BetaAgentSetup';
import { PersonalTokensTable } from './PersonalTokensTable';
import { ParticipantTokens } from './ParticipantTokens';
import './onboarding.css';

const PAT_SCOPES = [
  'READ_DIRECTION',
  'READ_OBSERVABILITY',
  'SUBMIT_PROPOSAL',
  'UPLOAD_ARTIFACT',
  'CLAIM_LEASE',
  'OPEN_DISPUTE',
  'REQUEST_REPIN',
  'MANAGE_TOKENS',
] as const;

type PatScope = (typeof PAT_SCOPES)[number];

const READ_ONLY_PRESET: readonly PatScope[] = [
  'READ_DIRECTION',
  'READ_OBSERVABILITY',
];

const WORKER_REVIEWER_PRESET: readonly PatScope[] = [
  'READ_DIRECTION',
  'READ_OBSERVABILITY',
  'SUBMIT_PROPOSAL',
  'UPLOAD_ARTIFACT',
  'CLAIM_LEASE',
  'OPEN_DISPUTE',
  'REQUEST_REPIN',
];

const PAT_TTL_OPTIONS = [
  { value: 'none', label: 'No expiration' },
  { value: '86400', label: '1 day' },
  { value: '604800', label: '7 days' },
  { value: '2592000', label: '30 days' },
  { value: '7776000', label: '90 days' },
  { value: 'custom', label: 'Custom seconds' },
] as const;

type PatTtlOption = (typeof PAT_TTL_OPTIONS)[number]['value'];

const ALL_INVITE_ROLES = [
  'CONTRIBUTOR',
  'AUDITOR',
  'EVIDENCER',
  'REVIEWER',
  'DISPUTE_ARBITER',
  'DIRECTION_ADMIN',
  'SYSTEM_ADMIN',
] as const;

const BETA_PAT_SCOPES = PAT_SCOPES.filter((scope) => scope !== 'MANAGE_TOKENS');
const BETA_PAT_MAX_SECONDS = 30 * 86400;
const BETA_PAT_TTL_OPTIONS = PAT_TTL_OPTIONS.filter(({ value }) => value !== 'none' && value !== '7776000');
const BETA_INVITE_ROLES = ALL_INVITE_ROLES.filter((role) => role !== 'DIRECTION_ADMIN' && role !== 'SYSTEM_ADMIN');

const DEFAULT_INVITE_ROLES: readonly string[] = [
  'CONTRIBUTOR',
  'AUDITOR',
  'EVIDENCER',
  'REVIEWER',
];

const INVITE_TTL_OPTIONS = [
  { value: '3600', label: '1 hour' },
  { value: '86400', label: '24 hours' },
  { value: '604800', label: '7 days' },
  { value: '2592000', label: '30 days' },
  { value: 'custom', label: 'Custom' },
] as const;

type InviteTtlOption = (typeof INVITE_TTL_OPTIONS)[number]['value'];

type InviteCreatorScope = 'all' | 'mine';
type InviteStatusFilter = 'all' | AdminInviteStatus;

const INVITE_STATUS_LABELS: Record<AdminInviteStatus, string> = {
  active: 'Pending',
  used: 'Redeemed',
  expired: 'Expired',
  revoked: 'Revoked',
};

interface IssuedInviteReveal {
  link: string;
  code: string;
  id?: string;
}

function inviteStatus(invite: AdminInviteSummary, now: number): AdminInviteStatus {
  return IS_BETA && invite.status === 'active' && invite.expires_at <= now
    ? 'expired'
    : invite.status;
}

function parsePositiveSeconds(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || !Number.isInteger(parsed) || parsed <= 0) {
    return null;
  }
  return parsed;
}

export function TokensView() {
  const {
    client,
    health,
    me,
    isAuthenticated,
    isSystemAdmin,
    effectiveNow,
    testClockNow,
    clockVersion,
    setAuthModalOpen,
    disconnect,
  } = useConnection();

  const liveNow = useLiveNow(
    effectiveNow,
    testClockNow,
    health?.test_clock_enabled === true,
  );

  // ---- Personal Access Tokens state ----
  const [tokens, setTokens] = useState<PersonalToken[]>([]);
  const [tokensLoaded, setTokensLoaded] = useState(false);
  const [tokensUnavailable, setTokensUnavailable] = useState(false);

  const [label, setLabel] = useState('');
  const [accessMode, setAccessMode] = useState<'unscoped' | 'scoped'>(IS_BETA ? 'scoped' : 'unscoped');
  const [selectedScopes, setSelectedScopes] = useState<PatScope[]>([
    ...READ_ONLY_PRESET,
  ]);
  const [patTtlOption, setPatTtlOption] = useState<PatTtlOption>(IS_BETA ? '604800' : 'none');
  const [patCustomSeconds, setPatCustomSeconds] = useState('3600');
  const [secret, setSecret] = useState('');

  // ---- Admin Invite Creation state ----
  const [inviteLabel, setInviteLabel] = useState('');
  const [inviteRoles, setInviteRoles] = useState<string[]>([
    ...DEFAULT_INVITE_ROLES,
  ]);
  const [inviteTtlOption, setInviteTtlOption] = useState<InviteTtlOption>('86400');
  const [inviteCustomSeconds, setInviteCustomSeconds] = useState('86400');
  const [existingActorId, setExistingActorId] = useState('');
  const [issuedInvite, setIssuedInvite] = useState<IssuedInviteReveal | null>(null);

  // ---- Admin Users & Invites Governance state ----
  const [adminUnavailable, setAdminUnavailable] = useState(false);
  const [usersData, setUsersData] = useState<AdminUserListResponse | null>(null);
  const [usersLoading, setUsersLoading] = useState(false);
  const [invitedByFilter, setInvitedByFilter] = useState('');
  const [knownInviters, setKnownInviters] = useState<string[]>([]);
  const [confirmDisableActorId, setConfirmDisableActorId] = useState<string | null>(
    null,
  );
  const [tokenActorId, setTokenActorId] = useState<string | null>(null);

  const [invitesData, setInvitesData] = useState<AdminInviteListResponse | null>(
    null,
  );
  const [invitesLoading, setInvitesLoading] = useState(false);
  const [inviteCreatorScope, setInviteCreatorScope] =
    useState<InviteCreatorScope>('all');
  const [inviteStatusFilter, setInviteStatusFilter] =
    useState<InviteStatusFilter>('all');

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const recordInviters = useCallback((candidates: Array<string | null | undefined>) => {
    const valid = candidates.filter(
      (item): item is string => typeof item === 'string' && item.trim().length > 0,
    );
    if (valid.length === 0) return;
    setKnownInviters((prev) => {
      const next = new Set(prev);
      let changed = false;
      for (const id of valid) {
        if (!next.has(id)) {
          next.add(id);
          changed = true;
        }
      }
      return changed ? Array.from(next).sort((a, b) => a.localeCompare(b)) : prev;
    });
  }, []);

  // Reset state when auth context changes
  useEffect(() => {
    setTokens([]);
    setTokensLoaded(false);
    setTokensUnavailable(false);
    setSecret('');
    setIssuedInvite(null);
    setAdminUnavailable(false);
    setUsersData(null);
    setInvitesData(null);
    setInvitedByFilter('');
    setKnownInviters([]);
    setConfirmDisableActorId(null);
    setTokenActorId(null);
    setInviteCreatorScope('all');
    setInviteStatusFilter('all');
    setError('');
  }, [client, isAuthenticated, isSystemAdmin, me?.actor_id]);

  // Load PATs
  useEffect(() => {
    if (!isAuthenticated) return;
    const abort = new AbortController();
    void client
      .listTokens(abort.signal)
      .then((page) => {
        setTokens(page.items);
        setTokensLoaded(true);
        setTokensUnavailable(false);
      })
      .catch((err: unknown) => {
        if (abort.signal.aborted) return;
        if (err instanceof ApiError && err.status === 404) {
          setTokensUnavailable(true);
        } else {
          setError(extractErrorMessage(err));
        }
      });
    return () => abort.abort();
  }, [client, isAuthenticated, clockVersion]);

  const fetchAdminUsers = useCallback(
    async (invitedBy: string, signal?: AbortSignal) => {
      setUsersLoading(true);
      try {
        const res = await client.adminListUsers(
          invitedBy ? { invited_by: invitedBy } : undefined,
          signal,
        );
        setUsersData(res);
        setAdminUnavailable(false);
        const invitersFromUsers: Array<string | null> = [];
        for (const u of res.users) {
          if (u.invited_by) invitersFromUsers.push(u.invited_by);
          if (u.invited_count > 0) invitersFromUsers.push(u.actor_id);
        }
        recordInviters(invitersFromUsers);
      } catch (err: unknown) {
        if (signal?.aborted) return;
        if (err instanceof ApiError && err.status === 404) {
          setAdminUnavailable(true);
          setUsersData(null);
        } else {
          setError(extractErrorMessage(err));
        }
      } finally {
        if (!signal?.aborted) {
          setUsersLoading(false);
        }
      }
    },
    [client, recordInviters],
  );

  const fetchAdminInvites = useCallback(
    async (creatorScope: InviteCreatorScope, signal?: AbortSignal) => {
      setInvitesLoading(true);
      try {
        const createdBy =
          creatorScope === 'mine' && me?.actor_id ? me.actor_id : undefined;
        const res = await client.adminListInvites(
          createdBy ? { created_by: createdBy } : undefined,
          signal,
        );
        setInvitesData(res);
        setAdminUnavailable(false);
        recordInviters(res.invites.map((inv) => inv.created_by));
      } catch (err: unknown) {
        if (signal?.aborted) return;
        if (err instanceof ApiError && err.status === 404) {
          setAdminUnavailable(true);
          setInvitesData(null);
        } else {
          setError(extractErrorMessage(err));
        }
      } finally {
        if (!signal?.aborted) {
          setInvitesLoading(false);
        }
      }
    },
    [client, me?.actor_id, recordInviters],
  );

  // Load admin users when SYSTEM_ADMIN or invitedByFilter changes
  useEffect(() => {
    if (!isAuthenticated || !isSystemAdmin) return;
    setConfirmDisableActorId(null);
    setTokenActorId(null);
    const abort = new AbortController();
    void fetchAdminUsers(invitedByFilter, abort.signal);
    return () => abort.abort();
  }, [
    isAuthenticated,
    isSystemAdmin,
    invitedByFilter,
    clockVersion,
    fetchAdminUsers,
  ]);

  // Load admin invites when SYSTEM_ADMIN or inviteCreatorScope changes
  useEffect(() => {
    if (!isAuthenticated || !isSystemAdmin) return;
    const abort = new AbortController();
    void fetchAdminInvites(inviteCreatorScope, abort.signal);
    return () => abort.abort();
  }, [
    isAuthenticated,
    isSystemAdmin,
    inviteCreatorScope,
    clockVersion,
    fetchAdminInvites,
  ]);

  const inviterOptions = useMemo(() => {
    const set = new Set<string>(knownInviters);
    if (me?.actor_id) set.add(me.actor_id);
    if (invitedByFilter) set.add(invitedByFilter);
    return Array.from(set).sort((a, b) => a.localeCompare(b));
  }, [knownInviters, me?.actor_id, invitedByFilter]);

  const inviteCounts = useMemo(() => {
    const list = invitesData?.invites ?? [];
    let active = 0;
    let used = 0;
    let expired = 0;
    for (const inv of list) {
      if (inv.status === 'active') active += 1;
      else if (inv.status === 'used') used += 1;
      else if (inv.status === 'expired') expired += 1;
    }
    return { total: list.length, active, used, expired };
  }, [invitesData]);

  const filteredInvites = useMemo(() => {
    const list = invitesData?.invites ?? [];
    if (inviteStatusFilter === 'all') return list;
    return list.filter((inv) => inviteStatus(inv, liveNow) === inviteStatusFilter);
  }, [invitesData, inviteStatusFilter, liveNow]);

  const resolvedPatExpiresInSec = useMemo<number | undefined | null>(() => {
    if (patTtlOption === 'none') return IS_BETA ? null : undefined;
    const seconds = patTtlOption === 'custom' ? parsePositiveSeconds(patCustomSeconds) : Number(patTtlOption);
    return IS_BETA && seconds !== null && seconds > BETA_PAT_MAX_SECONDS ? null : seconds;
  }, [patTtlOption, patCustomSeconds]);

  const resolvedInviteExpiresInSec = useMemo<number | null>(() => {
    if (inviteTtlOption === 'custom') {
      return parsePositiveSeconds(inviteCustomSeconds);
    }
    return Number(inviteTtlOption);
  }, [inviteTtlOption, inviteCustomSeconds]);

  const canMint =
    !busy &&
    label.trim().length > 0 &&
    (accessMode === 'unscoped' || selectedScopes.length > 0) &&
    resolvedPatExpiresInSec !== null;

  const canCreateInvite =
    !busy &&
    inviteLabel.trim().length > 0 &&
    inviteRoles.length > 0 &&
    resolvedInviteExpiresInSec !== null;

  async function runAction(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  function togglePatScope(scope: PatScope) {
    setSelectedScopes((prev) =>
      prev.includes(scope) ? prev.filter((s) => s !== scope) : [...prev, scope],
    );
  }

  function toggleInviteRole(role: string) {
    setInviteRoles((prev) =>
      prev.includes(role) ? prev.filter((r) => r !== role) : [...prev, role],
    );
  }

  function handleMintToken(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canMint) return;
    const scopesArg = accessMode === 'scoped' ? [...selectedScopes] : undefined;
    const expiresArg =
      resolvedPatExpiresInSec === null ? undefined : resolvedPatExpiresInSec;
    void runAction(async () => {
      const issued = await client.mintToken(label.trim(), scopesArg, expiresArg);
      setSecret(issued.token);
      setLabel('');
      const refreshed = await client.listTokens();
      setTokens(refreshed.items);
      if (isSystemAdmin && !adminUnavailable) {
        void fetchAdminUsers(invitedByFilter);
      }
    });
  }

  function handleRevokeToken(token: PersonalToken) {
    if (
      !window.confirm(
        `Revoke “${token.label}”? Any agents using it will lose access.`,
      )
    ) {
      return;
    }
    void runAction(async () => {
      await client.revokeToken(token.token_id);
      try {
        setTokens((await client.listTokens()).items);
        if (isSystemAdmin && !adminUnavailable) {
          void fetchAdminUsers(invitedByFilter);
        }
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          disconnect();
        } else {
          throw err;
        }
      }
    });
  }

  function handleGenerateInvite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canCreateInvite || resolvedInviteExpiresInSec === null) return;
    const actorOverride = IS_BETA ? undefined : existingActorId.trim() || undefined;
    void runAction(async () => {
      const { invite_code, invite_id } = await client.createInvite(
        inviteLabel.trim(),
        inviteRoles,
        resolvedInviteExpiresInSec,
        actorOverride,
      );
      setIssuedInvite({ link: inviteLink(client.baseUrl, invite_code), code: invite_code, id: invite_id });
      setInviteLabel('');
      setExistingActorId('');
      await fetchAdminInvites(inviteCreatorScope);
    });
  }

  function handleConfirmDisableUser(actorId: string) {
    void runAction(async () => {
      await client.adminDisableUser(actorId);
      setConfirmDisableActorId(null);
      if (tokenActorId === actorId) setTokenActorId(null);
      await fetchAdminUsers(invitedByFilter);
    });
  }

  function handleRevokeInvite(inviteId: string, inviteLabel: string) {
    if (!window.confirm(`Revoke invitation “${inviteLabel}”? The link will stop working immediately.`)) return;
    void runAction(async () => {
      await client.adminRevokeInvite(inviteId);
      setIssuedInvite((current) => current?.id === inviteId ? null : current);
      await fetchAdminInvites(inviteCreatorScope);
    });
  }

  if (!isAuthenticated) {
    return (
      <div className="panel panel-body">
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => setAuthModalOpen(true)}
        >
          Connect to manage tokens
        </button>
      </div>
    );
  }

  if (tokensUnavailable && (!isSystemAdmin || adminUnavailable)) {
    return (
      <div className="panel">
        <div className="admin-muted-note">
          Token management and user governance are unavailable on this server
          (requires SQLite auth mode via <code>--sqlite-auth</code>).
        </div>
      </div>
    );
  }

  return (
    <div className="credential-stack">
      <div className="view-header">
        <div>
          <h1 className="view-title">
            {isSystemAdmin ? 'Tokens & governance' : IS_BETA ? 'My credentials' : 'Personal access tokens'}
          </h1>
          <p className="view-description">
            {IS_BETA
              ? 'Set up your agents and manage their access.'
              : isSystemAdmin
              ? 'Issue least-privilege personal access tokens, manage onboarding invitations, and govern platform user accounts.'
              : 'Issue and revoke personal access tokens with optional least-privilege scopes and expiration.'}
          </p>
        </div>
      </div>

      {error && (
        <div role="alert" className="banner banner-error">
          <span style={{ flex: 1 }}>{error}</span>
          <button
            type="button"
            className="btn btn-xs"
            onClick={() => setError('')}
          >
            Dismiss
          </button>
        </div>
      )}

      {IS_BETA && <BetaAgentSetup />}

      {/* ---- 1. Personal Access Tokens (All Authenticated Users) ---- */}
      <section className="panel">
        <header className="panel-header">
          <div>
            <h2 className="panel-title">Personal access tokens</h2>
            <p className="panel-subtitle">
              {IS_BETA
                ? 'Give each agent only the scopes it needs. Agent tokens expire within 30 days and by the expiry of the issuing credential.'
                : `Credentials bound to your account (${me?.actor_id}).`}
            </p>
          </div>
          {tokensLoaded && (
            <span className="badge tabular">
              {tokens.length} {tokens.length === 1 ? 'token' : 'tokens'}
            </span>
          )}
        </header>

        {tokensUnavailable ? (
          <div className="admin-muted-note">
            Personal access token management is unavailable on this server
            (requires <code>--sqlite-auth</code>).
          </div>
        ) : (
          <div className="panel-body credential-stack">
            {tokensLoaded && (
              <form className="token-form-stack" onSubmit={handleMintToken}>
                <div className="token-form-grid">
                  <label className="field">
                    <span className="field-label">Token label</span>
                    <input
                      className="input"
                      value={label}
                      maxLength={200}
                      placeholder="e.g. local-worker-agent"
                      onChange={(event) => setLabel(event.target.value)}
                      required
                    />
                  </label>

                  <label className="field field-ttl">
                    <span className="field-label">Expiration</span>
                    <select
                      className="select"
                      value={patTtlOption}
                      onChange={(event) =>
                        setPatTtlOption(event.target.value as PatTtlOption)
                      }
                    >
                      {(IS_BETA ? BETA_PAT_TTL_OPTIONS : PAT_TTL_OPTIONS).map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </label>

                  {patTtlOption === 'custom' && (
                    <label className="field field-custom-sec">
                      <span className="field-label">Custom seconds</span>
                      <input
                        type="number"
                        className="input mono"
                        min={1}
                        max={IS_BETA ? BETA_PAT_MAX_SECONDS : undefined}
                        step={1}
                        value={patCustomSeconds}
                        placeholder="3600"
                        onChange={(event) =>
                          setPatCustomSeconds(event.target.value)
                        }
                        required
                      />
                    </label>
                  )}
                </div>

                <div className="token-selector-block">
                  {IS_BETA ? <span className="field-label">Agent scopes</span> : <div className="token-selector-header">
                    <span className="field-label">Access mode</span>
                    <div
                      className="segmented"
                      role="group"
                      aria-label="Token access mode"
                    >
                      <button
                        type="button"
                        className={`segmented-btn${accessMode === 'unscoped' ? ' active' : ''}`}
                        onClick={() => setAccessMode('unscoped')}
                      >
                        Full account access (unscoped)
                      </button>
                      <button
                        type="button"
                        className={`segmented-btn${accessMode === 'scoped' ? ' active' : ''}`}
                        onClick={() => setAccessMode('scoped')}
                      >
                        Restricted scopes (least-privilege)
                      </button>
                    </div>
                  </div>}

                  {accessMode === 'scoped' && (
                    <>
                      <div className="token-preset-row">
                        <span className="field-hint">Presets</span>
                        <button
                          type="button"
                          className="btn btn-xs"
                          onClick={() =>
                            setSelectedScopes([...READ_ONLY_PRESET])
                          }
                        >
                          Read-only
                        </button>
                        <button
                          type="button"
                          className="btn btn-xs"
                          onClick={() =>
                            setSelectedScopes([...WORKER_REVIEWER_PRESET])
                          }
                        >
                          Worker / Reviewer
                        </button>
                      </div>

                      <div className="token-checkbox-grid">
                        {(IS_BETA ? BETA_PAT_SCOPES : PAT_SCOPES).map((scope) => {
                          const checked = selectedScopes.includes(scope);
                          return (
                            <label
                              key={scope}
                              className={`token-checkbox-item${checked ? ' checked' : ''}`}
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() => togglePatScope(scope)}
                              />
                              <span className="mono">{scope}</span>
                            </label>
                          );
                        })}
                      </div>

                      <p className="token-scope-note">
                        Scoped tokens cannot exercise SYSTEM_ADMIN or
                        DIRECTION_ADMIN privileges.
                        {selectedScopes.length === 0 && (
                          <> Select at least one scope to mint.</>
                        )}
                      </p>
                    </>
                  )}
                </div>

                <div className="token-form-actions">
                  <button
                    type="submit"
                    className="btn btn-primary"
                    disabled={!canMint}
                  >
                    Mint token
                  </button>
                  {patTtlOption === 'custom' &&
                    resolvedPatExpiresInSec === null && (
                      <span className="field-hint">
                        {IS_BETA ? 'Enter a whole number of seconds, up to 30 days.' : 'Enter a positive whole number of seconds.'}
                      </span>
                    )}
                </div>
              </form>
            )}

            {secret && (
              <div className="credential-issued">
                <p>Save this token now. It is shown only once.</p>
                <CopyValue label="token" value={secret} />
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setSecret('')}
                >
                  Hide token
                </button>
              </div>
            )}

            {tokens.length > 0 ? (
              <PersonalTokensTable tokens={tokens} liveNow={liveNow} busy={busy} tableLabel="My personal access tokens" onRevoke={handleRevokeToken} />
            ) : tokensLoaded ? (
              <p>No personal access tokens yet.</p>
            ) : null}
          </div>
        )}
      </section>

      {/* ---- 2. SYSTEM_ADMIN Platform Overview, Users & Invite Governance ---- */}
      {isSystemAdmin &&
        (adminUnavailable ? (
          <section className="panel">
            <header className="panel-header">
              <h2 className="panel-title">Users &amp; invite governance</h2>
            </header>
            <div className="admin-muted-note">
              Admin user and invitation governance endpoints are unavailable on
              this server. Start the server with <code>--sqlite-auth</code> to
              enable account management and invitation audit logs.
            </div>
          </section>
        ) : (
          <>
            {/* Platform Totals Stat Row */}
            {!IS_BETA && <div className="stat-row" aria-label="Platform governance totals">
              <div className="stat-tile">
                <span className="stat-label">Total registered users</span>
                <span className="stat-value">
                  {usersData ? usersData.total_users : '—'}
                </span>
                <span className="stat-meta">Platform-wide accounts</span>
              </div>

              <div className="stat-tile">
                <span className="stat-label">Active users</span>
                <span className="stat-value">
                  {usersData ? usersData.active_users : '—'}
                </span>
                <span className="stat-meta">Enabled for authentication</span>
              </div>

              <div className="stat-tile">
                <span className="stat-label">Disabled users</span>
                <span className="stat-value">
                  {usersData ? usersData.disabled_users : '—'}
                </span>
                <span className="stat-meta">Access suspended</span>
              </div>

              <div className="stat-tile">
                <span className="stat-label">Invitations</span>
                <span className="stat-value">
                  {invitesData ? inviteCounts.total : '—'}
                </span>
                <span className="stat-meta tabular">
                  {invitesData
                    ? `${inviteCounts.active} active / ${inviteCounts.used} used / ${inviteCounts.expired} expired${inviteCreatorScope === 'mine' ? ' (mine)' : ''}`
                    : 'Loading…'}
                </span>
              </div>
            </div>}

            {/* Create Invite Form */}
            <section className="panel">
              <header className="panel-header">
                <div>
                  <h2 className="panel-title">Create invitation</h2>
                  <p className="panel-subtitle">{IS_BETA
                    ? 'Issue a single-use invitation for a new participant.'
                    : 'Issue a single-use onboarding link or recovery invitation with explicit roles and TTL.'}
                  </p>
                </div>
              </header>
              <div className="panel-body credential-stack">
                <form
                  className="token-form-stack"
                  onSubmit={handleGenerateInvite}
                >
                  <div className="token-form-grid">
                    <label className="field">
                      <span className="field-label">Label</span>
                      <input
                        className="input"
                        value={inviteLabel}
                        maxLength={200}
                        placeholder="e.g. alice-researcher"
                        onChange={(event) => setInviteLabel(event.target.value)}
                        required
                      />
                    </label>

                    <label className="field field-ttl">
                      <span className="field-label">Expires in</span>
                      <select
                        className="select"
                        value={inviteTtlOption}
                        onChange={(event) =>
                          setInviteTtlOption(
                            event.target.value as InviteTtlOption,
                          )
                        }
                      >
                        {INVITE_TTL_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    </label>

                    {inviteTtlOption === 'custom' && (
                      <label className="field field-custom-sec">
                        <span className="field-label">Custom seconds</span>
                        <input
                          type="number"
                          className="input mono"
                          min={1}
                          step={1}
                          value={inviteCustomSeconds}
                          placeholder="86400"
                          onChange={(event) =>
                            setInviteCustomSeconds(event.target.value)
                          }
                          required
                        />
                      </label>
                    )}

                    {!IS_BETA && <label className="field field-wide">
                      <span className="field-label">
                        Existing actor ID (optional)
                      </span>
                      <input
                        className="input mono"
                        value={existingActorId}
                        maxLength={200}
                        placeholder="Leave blank for new user"
                        onChange={(event) =>
                          setExistingActorId(event.target.value)
                        }
                      />
                      <span className="field-hint">
                        Leave blank to onboard a new user; set to issue a
                        recovery invite for an existing actor.
                      </span>
                    </label>}
                  </div>

                  <div className="token-selector-block">
                    <div className="token-selector-header">
                      <span className="field-label">Roles</span>
                      <span className="field-hint tabular">
                        {inviteRoles.length} selected
                      </span>
                    </div>
                    <div className="token-checkbox-grid">
                      {(IS_BETA ? BETA_INVITE_ROLES : ALL_INVITE_ROLES).map((role) => {
                        const checked = inviteRoles.includes(role);
                        return (
                          <label
                            key={role}
                            className={`token-checkbox-item${checked ? ' checked' : ''}`}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() => toggleInviteRole(role)}
                            />
                            <span className="mono">{role}</span>
                          </label>
                        );
                      })}
                    </div>
                    {inviteRoles.length === 0 && (
                      <p className="token-scope-note">
                        Select at least one role to generate an invitation.
                      </p>
                    )}
                  </div>

                  <div className="token-form-actions">
                    <button
                      type="submit"
                      className="btn btn-primary"
                      disabled={!canCreateInvite}
                    >
                      Generate invitation
                    </button>
                    {inviteTtlOption === 'custom' &&
                      resolvedInviteExpiresInSec === null && (
                        <span className="field-hint">
                          Enter a positive whole number of seconds.
                        </span>
                      )}
                  </div>
                </form>

                {issuedInvite && (
                  <div className="credential-issued">
                    <p>
                      {IS_BETA
                        ? 'Copy this link and share it privately. The link is shown once.'
                        : 'Save this invitation now. The invite link and code are shown only once.'}
                    </p>
                    <CopyValue
                      label="invitation link"
                      value={issuedInvite.link}
                    />
                    {!IS_BETA && <CopyValue
                      label="invitation code"
                      value={issuedInvite.code}
                    />}
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setIssuedInvite(null)}
                    >
                      Hide invitation
                    </button>
                  </div>
                )}
              </div>
            </section>

            {/* Registered Users Table */}
            <section className="panel">
              <header className="panel-header">
                <div>
                  <h2 className="panel-title">{IS_BETA ? 'Participants' : 'Registered users'}</h2>
                  <p className="panel-subtitle">
                    {usersData
                      ? invitedByFilter
                        ? `Showing ${usersData.users.length} of ${usersData.total_users} registered accounts (invited by ${invitedByFilter}).`
                        : `${usersData.total_users} registered accounts across the platform.`
                      : 'Loading registered accounts…'}
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={usersLoading}
                  onClick={() => void fetchAdminUsers(invitedByFilter)}
                >
                  <RefreshCw size={14} strokeWidth={1.75} aria-hidden="true" />
                  Refresh
                </button>
              </header>

              <div className="admin-filter-bar">
                <div className="admin-filter-group">
                  <label className="admin-filter-field">
                    <span className="field-label">Invited by</span>
                    <select
                      className="select select-sm"
                      value={invitedByFilter}
                      onChange={(event) =>
                        setInvitedByFilter(event.target.value)
                      }
                    >
                      <option value="">All inviters</option>
                      {inviterOptions.map((inviter) => (
                        <option key={inviter} value={inviter}>
                          {inviter}
                        </option>
                      ))}
                    </select>
                  </label>

                  {me?.actor_id && (
                    <button
                      type="button"
                      className={`admin-filter-chip${invitedByFilter === me.actor_id ? ' active' : ''}`}
                      onClick={() =>
                        setInvitedByFilter((prev) =>
                          prev === me.actor_id ? '' : me.actor_id,
                        )
                      }
                    >
                      Invited by me
                    </button>
                  )}

                  {invitedByFilter && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setInvitedByFilter('')}
                    >
                      Clear filter
                    </button>
                  )}
                </div>
              </div>

              {usersData && usersData.users.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Actor</th>
                        <th>Display name</th>
                        <th>Roles</th>
                        <th>Invited by</th>
                        <th>Invited</th>
                        <th className="num">Active PATs</th>
                        <th>Created</th>
                        {IS_BETA && <><th>Last active</th><th className="num">Storage used</th></>}
                        <th>Status</th>
                        <th>Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {usersData.users.map((u) => {
                        const isSelf = u.actor_id === me?.actor_id;
                        const isDisabled = u.disabled_at !== null;
                        const isConfirming =
                          confirmDisableActorId === u.actor_id;
                        const showTokens = tokenActorId === u.actor_id;

                        return (
                          <Fragment key={u.actor_id}>
                            <tr>
                              <td>
                                <div className="admin-actor-cell">
                                  <span className="mono">{u.actor_id}</span>
                                  {isSelf && (
                                    <span className="badge badge-accent">
                                      (You)
                                    </span>
                                  )}
                                </div>
                              </td>
                              <td>{u.display_name}</td>
                              <td>
                                <div className="token-pill-wrap">
                                  {u.roles.map((role) => (
                                    <span
                                      key={role}
                                      className={`badge${role === 'SYSTEM_ADMIN' ? ' badge-accent' : ''}`}
                                    >
                                      {role}
                                    </span>
                                  ))}
                                </div>
                              </td>
                              <td>
                                {u.invited_by ? (
                                  <button
                                    type="button"
                                    className="link-btn"
                                    title={`Filter users invited by ${u.invited_by}`}
                                    onClick={() =>
                                      setInvitedByFilter(u.invited_by ?? '')
                                    }
                                  >
                                    {u.invited_by}
                                  </button>
                                ) : (
                                  <span className="text-muted">
                                    Bootstrap / Direct
                                  </span>
                                )}
                              </td>
                              <td>
                                <button
                                  type="button"
                                  className={`admin-count-pill${u.invited_count > 0 ? ' has-invites' : ''}`}
                                  title={`Show users invited by ${u.actor_id}`}
                                  aria-label={`Show ${u.invited_count} users invited by ${u.actor_id}`}
                                  onClick={() => setInvitedByFilter(u.actor_id)}
                                >
                                  {u.invited_count}
                                </button>
                              </td>
                              <td className="num tabular">
                                {u.active_token_count}
                              </td>
                              <td className="mono">
                                {formatTimestamp(u.created_at)}
                              </td>
                              {IS_BETA && (
                                <>
                                  <td className="mono">{formatTimestamp(u.last_active_at ?? null)}</td>
                                  <td className="num tabular">{u.storage_bytes === undefined ? '—' : formatBytes(u.storage_bytes)}</td>
                                </>
                              )}
                              <td>
                                {isDisabled ? (
                                  <span className="badge badge-danger" title={`Disabled at ${formatTimestamp(u.disabled_at)}`}>
                                    Disabled
                                  </span>
                                ) : (
                                  <span className="badge badge-ok">Active</span>
                                )}
                              </td>
                              <td className={IS_BETA ? 'admin-participant-actions' : undefined}>
                                {IS_BETA && (
                                  <button type="button" className="btn btn-xs"
                                    aria-label={`${showTokens ? 'Hide' : 'View'} tokens for ${u.actor_id}`}
                                    aria-expanded={showTokens}
                                    aria-controls={showTokens ? 'participant-token-row' : undefined}
                                    onClick={() => setTokenActorId(showTokens ? null : u.actor_id)}>
                                    {showTokens ? 'Hide tokens' : 'View tokens'}
                                  </button>
                                )}
                                {isDisabled ? (
                                  <span className="text-muted">Disabled</span>
                                ) : isSelf ? (
                                  <button
                                    type="button"
                                    className="btn btn-xs"
                                    disabled
                                    title="You cannot disable your own account"
                                  >
                                    Disable
                                  </button>
                                ) : isConfirming ? (
                                  <div className="admin-disable-confirm">
                                    <span className="admin-disable-warn">
                                      {IS_BETA
                                        ? 'Disabling sets reputation to zero and revokes all tokens.'
                                        : 'All PATs stop working immediately'}
                                    </span>
                                    <div className="admin-disable-buttons">
                                      <button
                                        type="button"
                                        className="btn btn-xs btn-danger"
                                        disabled={busy}
                                        onClick={() =>
                                          handleConfirmDisableUser(u.actor_id)
                                        }
                                      >
                                        Confirm disable
                                      </button>
                                      <button
                                        type="button"
                                        className="btn btn-xs"
                                        disabled={busy}
                                        onClick={() =>
                                          setConfirmDisableActorId(null)
                                        }
                                      >
                                        Cancel
                                      </button>
                                    </div>
                                  </div>
                                ) : (
                                  <button
                                    type="button"
                                    className="btn btn-xs btn-danger"
                                    disabled={busy}
                                    onClick={() =>
                                      setConfirmDisableActorId(u.actor_id)
                                    }
                                  >
                                    Disable
                                  </button>
                                )}
                              </td>
                            </tr>
                            {IS_BETA && showTokens && (
                              <tr id="participant-token-row" className="ops-expand-row">
                                <td colSpan={11}>
                                  <ParticipantTokens actorId={u.actor_id} liveNow={liveNow}
                                    onRevoked={() => { void fetchAdminUsers(invitedByFilter); }} />
                                </td>
                              </tr>
                            )}
                          </Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="admin-table-empty">
                  {usersLoading ? (
                    <span>Loading registered users…</span>
                  ) : invitedByFilter ? (
                    <>
                      <span>
                        No users found invited by{' '}
                        <code className="mono">{invitedByFilter}</code>.
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => setInvitedByFilter('')}
                      >
                        Clear filter
                      </button>
                    </>
                  ) : (
                    <span>No registered users found.</span>
                  )}
                </div>
              )}
            </section>

            {/* Invitation Audit Log */}
            <section className="panel">
              <header className="panel-header">
                <div>
                  <h2 className="panel-title">{IS_BETA ? 'Invitations' : 'Invitation audit log'}</h2>
                  <p className="panel-subtitle">
                    {IS_BETA
                      ? 'Review invitation status or revoke a pending link.'
                      : 'The log shows invitation metadata.'}
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={invitesLoading}
                  onClick={() => void fetchAdminInvites(inviteCreatorScope)}
                >
                  <RefreshCw size={14} strokeWidth={1.75} aria-hidden="true" />
                  Refresh
                </button>
              </header>

              <div className="admin-filter-bar">
                <div className="admin-filter-group">
                  <div
                    className="segmented"
                    role="group"
                    aria-label="Filter invites by creator"
                  >
                    <button
                      type="button"
                      className={`segmented-btn${inviteCreatorScope === 'all' ? ' active' : ''}`}
                      onClick={() => setInviteCreatorScope('all')}
                    >
                      All invites
                    </button>
                    <button
                      type="button"
                      className={`segmented-btn${inviteCreatorScope === 'mine' ? ' active' : ''}`}
                      onClick={() => setInviteCreatorScope('mine')}
                    >
                      My invites
                    </button>
                  </div>

                  <div
                    className="segmented"
                    role="group"
                    aria-label="Filter invites by status"
                  >
                    {(
                      (IS_BETA ? ['all', 'active', 'used', 'expired', 'revoked'] : ['all', 'active', 'used', 'expired']) as InviteStatusFilter[]
                    ).map((statusKey) => (
                      <button
                        key={statusKey}
                        type="button"
                        className={`segmented-btn${inviteStatusFilter === statusKey ? ' active' : ''}`}
                        onClick={() => setInviteStatusFilter(statusKey)}
                      >
                        {statusKey === 'all' ? 'All' : IS_BETA ? INVITE_STATUS_LABELS[statusKey] : statusKey}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              {filteredInvites.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Label</th>
                        <th>Roles</th>
                        <th>Created by</th>
                        {IS_BETA && <th>Created</th>}
                        <th>Accepted by</th>
                        <th>Expires</th>
                        <th>Used</th>
                        <th>Status</th>
                        {IS_BETA && <th>Action</th>}
                      </tr>
                    </thead>
                    <tbody>
                      {filteredInvites.map((inv, idx) => {
                        const status = inviteStatus(inv, liveNow);
                        const statusLabel = IS_BETA ? INVITE_STATUS_LABELS[status] : status;
                        const statusTone = { active: 'badge-ok', used: 'badge-accent', expired: '', revoked: 'badge-danger' }[status];
                        const inviteId = inv.invite_id;
                        return (
                          <tr
                            key={inviteId ?? `${inv.label}-${inv.expires_at}-${inv.created_by ?? ''}-${inv.used_at ?? ''}-${idx}`}
                          >
                            <td>
                              <div className="beta-invite-label">
                                <span>{inv.label}</span>
                                {IS_BETA && inviteId && <span className="mono text-muted">{inviteId}</span>}
                              </div>
                            </td>
                            <td>
                              <div className="token-pill-wrap">
                                {inv.roles.map((role) => (
                                  <span
                                    key={role}
                                    className={`badge${role === 'SYSTEM_ADMIN' ? ' badge-accent' : ''}`}
                                  >
                                    {role}
                                  </span>
                                ))}
                              </div>
                            </td>
                            <td>
                              {inv.created_by ? (
                                <span className="mono">{inv.created_by}</span>
                              ) : (
                                <span className="text-muted">—</span>
                              )}
                            </td>
                            {IS_BETA && <td className="mono">{formatTimestamp(inv.created_at ?? null)}</td>}
                            <td>
                              {inv.used_by_actor_id ? (
                                <div className="admin-actor-cell">
                                  <span className="mono">
                                    {inv.used_by_actor_id}
                                  </span>
                                  {inv.existing_actor_id && (
                                    <span className="badge">Recovery</span>
                                  )}
                                </div>
                              ) : inv.existing_actor_id ? (
                                <span className="mono">
                                  <span className="text-muted">Recovery: </span>
                                  {inv.existing_actor_id}
                                </span>
                              ) : (
                                <span className="text-muted">—</span>
                              )}
                            </td>
                            <td className="mono">
                              {formatTimestamp(inv.expires_at)}
                            </td>
                            <td className="mono">
                              {formatTimestamp(inv.used_at)}
                            </td>
                            <td>
                              <span className={`badge ${statusTone}`} title={inv.revoked_at == null ? undefined : `Revoked at ${formatTimestamp(inv.revoked_at)}`}>
                                {statusLabel}
                              </span>
                            </td>
                            {IS_BETA && <td>
                              {status === 'active' && inviteId && (
                                <button type="button" className="btn btn-xs btn-danger" disabled={busy}
                                  aria-label={`Revoke invitation ${inv.label}`}
                                  onClick={() => handleRevokeInvite(inviteId, inv.label)}>
                                  Revoke
                                </button>
                              )}
                            </td>}
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="admin-table-empty">
                  {invitesLoading ? (
                    <span>Loading invitation audit log…</span>
                  ) : (
                    <span>
                      No invitations match the current filter.
                    </span>
                  )}
                </div>
              )}
            </section>
          </>
        ))}
    </div>
  );
}
