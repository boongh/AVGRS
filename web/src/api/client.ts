/**
 * Typed HTTP client for the AVGRS REST API (v0.1 + v0.1.1).
 * Uses Authorization: Bearer <token> header only (never query-string tokens).
 */

import { apiBaseUrl, IS_BETA } from '../beta';
import type {
  ActivityKind,
  ActivityListResponse,
  ActorListResponse,
  AdminCanariesSummaryResponse,
  AdminDisableUserResponse,
  AdminInviteListResponse,
  AdminOverviewResponse,
  AdminRepLedgerResponse,
  AdminRepPairsResponse,
  AdminReputationResponse,
  AdminSchedulerResponse,
  AdminUserListResponse,
  ArtifactMetadata,
  CreateDirectionRequest,
  CreateDisputeRequest,
  CreateNodeRequest,
  DirectionGraphResponse,
  DirectionLifecycleActionRequest,
  DirectionListResponse,
  DirectionResponse,
  DirectionStatus,
  DisputeListResponse,
  DisputeResponse,
  DisputeStatus,
  EdgeListResponse,
  ErrorEnvelope,
  ExternalRefListResponse,
  ExternalRefLookupResponse,
  FrontierResponse,
  HealthResponse,
  InformationalRelation,
  JsonObject,
  LeaseClaimRequest,
  LeaseClaimResponse,
  LeaseListResponse,
  LeaseReleaseRequest,
  LeaseReleaseResponse,
  LeaseRenewRequest,
  LeaseRenewResponse,
  LeaseStatus,
  LeaseSubmitRequest,
  LeaseSubmitResponse,
  LineageDirection,
  MeResponse,
  MetricOrder,
  NodeDetailResponse,
  NodeEventsResponse,
  NodeListResponse,
  NodeStage,
  RepinListResponse,
  RepinRequest,
  RepinResponse,
  RepinStatus,
  ReputationResponse,
  SubgraphRequest,
  SubgraphResponse,
  TestCanaryRequest,
  TestCanaryResponse,
  TestClockAdvanceResponse,
  TestClockResponse,
  TestReputationRequest,
  TestReputationResponse,
  UpdateDirectionConfigRequest,
  WorkKind,
} from './types';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: JsonObject;

  constructor(
    status: number,
    code: string,
    message: string,
    details: JsonObject = {},
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }

}

export interface PersonalToken {
  token_id: string;
  actor_id: string;
  label: string;
  scopes: string[] | null;
  expires_at: number | null;
  revoked_at: number | null;
  last_used_at: number | null;
  created_at: number;
}

export interface MintedToken {
  actor_id: string;
  token: string;
}

export interface RequestOptions {
  idempotencyKey?: string;
  signal?: AbortSignal;
}

export interface ArtifactDownloadResult {
  sha256: string;
  contentType: string;
  contentLength: number | null;
  etag: string | null;
  blob: Blob;
  text: () => Promise<string>;
}

function buildQuery(params: Record<string, string | number | boolean | undefined | null>): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      qs.set(key, String(value));
    }
  }
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : '';
}

export function generateIdempotencyKey(prefix = 'ui'): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export class AvgrsApiClient {
  readonly baseUrl: string;
  private readonly token: string;

  constructor(
    baseUrl: string,
    token: string,
    private readonly session?: {
      signal: AbortSignal;
      checkExpiry: () => void;
      onUnauthorized: () => void;
    },
  ) {
    this.baseUrl = apiBaseUrl(baseUrl);
    this.token = token.trim();
  }

  get sessionClosed(): boolean {
    return this.session?.signal.aborted ?? false;
  }

  private async send(path: string, init: RequestInit): Promise<Response> {
    this.session?.checkExpiry();
    const sessionSignal = this.session?.signal;
    sessionSignal?.throwIfAborted();
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      ...(IS_BETA ? { cache: 'no-store', redirect: 'error', mode: 'same-origin' } : {}),
      signal: sessionSignal && init.signal
        ? AbortSignal.any([sessionSignal, init.signal])
        : sessionSignal ?? init.signal,
    });
    if (response.status === 401) this.session?.onUnauthorized();
    return response;
  }

  private buildHeaders(extra?: Record<string, string>): Headers {
    const headers = new Headers(extra);
    if (this.token) {
      headers.set('Authorization', `Bearer ${this.token}`);
    }
    return headers;
  }

  private async parseError(response: Response): Promise<ApiError> {
    const fallbackMessage = `HTTP ${response.status} ${response.statusText || 'Request failed'}`;
    try {
      const parsed = (await response.json()) as Partial<ErrorEnvelope>;
      if (parsed && parsed.error && typeof parsed.error === 'object') {
        return new ApiError(
          response.status,
          parsed.error.code || `HTTP_${response.status}`,
          parsed.error.message || fallbackMessage,
          parsed.error.details || {},
        );
      }
    } catch {
      // Fall through to generic status error
    }
    return new ApiError(response.status, `HTTP_${response.status}`, fallbackMessage);
  }

  private async requestJson<T>(
    method: string,
    path: string,
    body?: unknown,
    options?: RequestOptions,
  ): Promise<T> {
    const headers = this.buildHeaders({ Accept: 'application/json' });
    if (/^\/api\/v1\/admin\/(users|invites|reputation)(\?|$)/.test(path)) {
      headers.set('AVGRS-Governance', 'extended');
    }
    if (body !== undefined) {
      headers.set('Content-Type', 'application/json');
    }
    if (options?.idempotencyKey) {
      headers.set('Idempotency-Key', options.idempotencyKey);
    }

    const response = await this.send(path, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: options?.signal,
    });

    if (!response.ok) {
      throw await this.parseError(response);
    }

    return response.status === 204 ? (undefined as T) : (await response.json()) as T;
  }

  // ---- System & Auth ----

  async getHealth(signal?: AbortSignal): Promise<HealthResponse> {
    return this.requestJson<HealthResponse>('GET', '/api/v1/health', undefined, { signal });
  }

  async getMe(signal?: AbortSignal): Promise<MeResponse> {
    return this.requestJson<MeResponse>('GET', '/api/v1/me', undefined, { signal });
  }

  async getMyReputation(signal?: AbortSignal): Promise<ReputationResponse> {
    return this.requestJson<ReputationResponse>(
      'GET',
      '/api/v1/me/reputation',
      undefined,
      { signal },
    );
  }

  acceptInvite(inviteCode: string, username: string): Promise<MintedToken> {
    return this.requestJson('POST', '/api/v1/invites/accept', {
      invite_code: inviteCode,
      username,
    }, { idempotencyKey: generateIdempotencyKey('join') });
  }

  listTokens(signal?: AbortSignal): Promise<{ items: PersonalToken[] }> {
    return this.requestJson('GET', '/api/v1/me/tokens', undefined, { signal });
  }

  mintToken(
    label: string,
    scopes?: string[],
    expiresInSec?: number,
  ): Promise<MintedToken & { token_id: string }> {
    const body: Record<string, unknown> = { label };
    if (scopes !== undefined) {
      body.scopes = scopes;
    }
    if (expiresInSec !== undefined) {
      body.expires_in_sec = expiresInSec;
    }
    return this.requestJson('POST', '/api/v1/me/tokens', body, {
      idempotencyKey: generateIdempotencyKey('token'),
    });
  }

  revokeToken(tokenId: string): Promise<void> {
    return this.requestJson('DELETE', `/api/v1/me/tokens/${encodeURIComponent(tokenId)}`);
  }

  createInvite(
    label: string,
    roles: string[],
    expiresInSec: number,
    existingActorId?: string,
  ): Promise<{ invite_code: string; invite_id?: string }> {
    const body: Record<string, unknown> = {
      label,
      roles,
      expires_in_sec: expiresInSec,
    };
    const trimmedActorId = existingActorId?.trim();
    if (trimmedActorId) {
      body.existing_actor_id = trimmedActorId;
    }
    return this.requestJson('POST', '/api/v1/admin/invites', body, {
      idempotencyKey: generateIdempotencyKey('invite'),
    });
  }

  // ---- Dev Test Clock & Fixtures ----

  async getTestClock(signal?: AbortSignal): Promise<TestClockResponse> {
    return this.requestJson<TestClockResponse>('GET', '/api/v1/_test/clock', undefined, { signal });
  }

  async advanceTestClock(
    seconds: number,
    signal?: AbortSignal,
  ): Promise<TestClockAdvanceResponse> {
    return this.requestJson<TestClockAdvanceResponse>(
      'POST',
      '/api/v1/_test/clock/advance',
      { seconds },
      { signal },
    );
  }

  async setTestReputation(
    payload: TestReputationRequest,
    signal?: AbortSignal,
  ): Promise<TestReputationResponse> {
    return this.requestJson<TestReputationResponse>(
      'POST',
      '/api/v1/_test/reputation',
      payload,
      { signal },
    );
  }

  async registerTestCanary(
    payload: TestCanaryRequest,
    signal?: AbortSignal,
  ): Promise<TestCanaryResponse> {
    return this.requestJson<TestCanaryResponse>(
      'POST',
      '/api/v1/_test/canaries',
      payload,
      { signal },
    );
  }

  // ---- Directions ----

  async listDirections(
    params?: {
      status?: DirectionStatus;
      runner_type?: string;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<DirectionListResponse> {
    const qs = buildQuery({
      status: params?.status,
      runner_type: params?.runner_type,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<DirectionListResponse>(
      'GET',
      `/api/v1/directions${qs}`,
      undefined,
      { signal },
    );
  }

  async getDirection(directionId: string, signal?: AbortSignal): Promise<DirectionResponse> {
    return this.requestJson<DirectionResponse>(
      'GET',
      `/api/v1/directions/${encodeURIComponent(directionId)}`,
      undefined,
      { signal },
    );
  }

  async createDirection(
    payload: CreateDirectionRequest,
    options?: RequestOptions,
  ): Promise<DirectionResponse> {
    return this.requestJson<DirectionResponse>('POST', '/api/v1/directions', payload, {
      idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('dir-create'),
      signal: options?.signal,
    });
  }

  async approveDirection(
    directionId: string,
    payload?: DirectionLifecycleActionRequest,
    options?: RequestOptions,
  ): Promise<DirectionResponse> {
    return this.requestJson<DirectionResponse>(
      'POST',
      `/api/v1/directions/${encodeURIComponent(directionId)}/approve`,
      payload ?? {},
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('dir-approve'),
        signal: options?.signal,
      },
    );
  }

  async denyDirection(
    directionId: string,
    payload?: DirectionLifecycleActionRequest,
    options?: RequestOptions,
  ): Promise<DirectionResponse> {
    return this.requestJson<DirectionResponse>(
      'POST',
      `/api/v1/directions/${encodeURIComponent(directionId)}/deny`,
      payload ?? {},
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('dir-deny'),
        signal: options?.signal,
      },
    );
  }

  async archiveDirection(
    directionId: string,
    payload?: DirectionLifecycleActionRequest,
    options?: RequestOptions,
  ): Promise<DirectionResponse> {
    return this.requestJson<DirectionResponse>(
      'POST',
      `/api/v1/directions/${encodeURIComponent(directionId)}/archive`,
      payload ?? {},
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('dir-archive'),
        signal: options?.signal,
      },
    );
  }

  async updateDirectionConfig(
    directionId: string,
    patch: UpdateDirectionConfigRequest,
    options?: RequestOptions,
  ): Promise<DirectionResponse> {
    return this.requestJson<DirectionResponse>(
      'PATCH',
      `/api/v1/directions/${encodeURIComponent(directionId)}/config`,
      patch,
      options,
    );
  }

  // ---- Nodes, Frontier, Graph, Lineage, Subgraph, Edges ----

  async createNode(
    directionId: string,
    payload: CreateNodeRequest,
    options?: RequestOptions,
  ): Promise<NodeDetailResponse> {
    return this.requestJson<NodeDetailResponse>(
      'POST',
      `/api/v1/directions/${encodeURIComponent(directionId)}/nodes`,
      payload,
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('node-create'),
        signal: options?.signal,
      },
    );
  }

  async listDirectionNodes(
    directionId: string,
    params?: {
      stage?: NodeStage;
      exclude_tainted?: boolean;
      exclude_disputed?: boolean;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<NodeListResponse> {
    const qs = buildQuery({
      stage: params?.stage,
      exclude_tainted: params?.exclude_tainted,
      exclude_disputed: params?.exclude_disputed,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<NodeListResponse>(
      'GET',
      `/api/v1/directions/${encodeURIComponent(directionId)}/nodes${qs}`,
      undefined,
      { signal },
    );
  }

  async getDirectionFrontier(
    directionId: string,
    params?: {
      sort_by?: string;
      order?: MetricOrder;
      exclude_tainted?: boolean;
      exclude_disputed?: boolean;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<FrontierResponse> {
    const qs = buildQuery({
      sort_by: params?.sort_by,
      order: params?.order,
      exclude_tainted: params?.exclude_tainted,
      exclude_disputed: params?.exclude_disputed,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<FrontierResponse>(
      'GET',
      `/api/v1/directions/${encodeURIComponent(directionId)}/frontier${qs}`,
      undefined,
      { signal },
    );
  }

  async getDirectionGraph(
    directionId: string,
    params?: { include_informational?: boolean },
    signal?: AbortSignal,
  ): Promise<DirectionGraphResponse> {
    const qs = buildQuery({
      include_informational: params?.include_informational,
    });
    return this.requestJson<DirectionGraphResponse>(
      'GET',
      `/api/v1/directions/${encodeURIComponent(directionId)}/graph${qs}`,
      undefined,
      { signal },
    );
  }

  async getNode(nodeId: string, signal?: AbortSignal): Promise<NodeDetailResponse> {
    return this.requestJson<NodeDetailResponse>(
      'GET',
      `/api/v1/nodes/${encodeURIComponent(nodeId)}`,
      undefined,
      { signal },
    );
  }

  async getNodeEvents(nodeId: string, signal?: AbortSignal): Promise<NodeEventsResponse> {
    return this.requestJson<NodeEventsResponse>(
      'GET',
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/events`,
      undefined,
      { signal },
    );
  }

  async getNodeLineage(
    nodeId: string,
    params?: {
      direction?: LineageDirection;
      depth?: number;
      include_informational?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<SubgraphResponse> {
    const qs = buildQuery({
      direction: params?.direction,
      depth: params?.depth,
      include_informational: params?.include_informational,
    });
    return this.requestJson<SubgraphResponse>(
      'GET',
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/lineage${qs}`,
      undefined,
      { signal },
    );
  }

  async querySubgraph(
    payload: SubgraphRequest,
    signal?: AbortSignal,
  ): Promise<SubgraphResponse> {
    return this.requestJson<SubgraphResponse>('POST', '/api/v1/graph/subgraph', payload, {
      signal,
    });
  }

  async listEdges(
    params?: {
      relation?: InformationalRelation;
      direction_id?: string;
      source_node_id?: string;
      target_node_id?: string;
      include_inactive?: boolean;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<EdgeListResponse> {
    const qs = buildQuery({
      relation: params?.relation,
      direction_id: params?.direction_id,
      source_node_id: params?.source_node_id,
      target_node_id: params?.target_node_id,
      include_inactive: params?.include_inactive,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<EdgeListResponse>('GET', `/api/v1/edges${qs}`, undefined, { signal });
  }

  // ---- ExternalRefs (public lookup by uri + authenticated directory list) ----

  async lookupExternalRef(
    uri: string,
    params?: { cursor?: string; limit?: number },
    signal?: AbortSignal,
  ): Promise<ExternalRefLookupResponse> {
    const qs = buildQuery({
      uri,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<ExternalRefLookupResponse>(
      'GET',
      `/api/v1/external-refs${qs}`,
      undefined,
      { signal },
    );
  }

  async listExternalRefs(
    params?: {
      direction_id?: string;
      q?: string;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<ExternalRefListResponse> {
    const qs = buildQuery({
      direction_id: params?.direction_id,
      q: params?.q,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<ExternalRefListResponse>(
      'GET',
      `/api/v1/external-refs${qs}`,
      undefined,
      { signal },
    );
  }

  // ---- Artifacts ----

  async uploadArtifact(
    data: Blob | Uint8Array | string,
    mediaType: string,
    options?: RequestOptions & { expectedSha256?: string },
  ): Promise<ArtifactMetadata> {
    const headers = this.buildHeaders({
      'Content-Type': mediaType,
      Accept: 'application/json',
    });
    if (options?.expectedSha256) {
      headers.set('X-Expected-Sha256', options.expectedSha256);
    }
    headers.set(
      'Idempotency-Key',
      options?.idempotencyKey ?? generateIdempotencyKey('artifact-upload'),
    );

    const body: BodyInit =
      typeof data === 'string'
        ? data
        : data instanceof Blob
          ? data
          : new Blob([new Uint8Array(data)], { type: mediaType });

    const response = await this.send('/api/v1/artifacts', {
      method: 'POST',
      headers,
      body,
      signal: options?.signal,
    });
    if (!response.ok) {
      throw await this.parseError(response);
    }
    return (await response.json()) as ArtifactMetadata;
  }

  async downloadArtifact(
    sha256: string,
    signal?: AbortSignal,
  ): Promise<ArtifactDownloadResult> {
    const headers = this.buildHeaders();
    const response = await this.send(
      `/api/v1/artifacts/${encodeURIComponent(sha256)}`,
      {
        method: 'GET',
        headers,
        signal,
      },
    );
    if (!response.ok) {
      throw await this.parseError(response);
    }
    const contentType = response.headers.get('Content-Type') || 'application/octet-stream';
    const rawLength = response.headers.get('Content-Length');
    const contentLength = rawLength !== null ? Number(rawLength) : null;
    const etag = response.headers.get('ETag');
    const blob = await response.blob();
    return {
      sha256,
      contentType,
      contentLength: Number.isFinite(contentLength) ? contentLength : blob.size,
      etag,
      blob,
      text: () => blob.text(),
    };
  }

  // ---- Leases ----

  async listLeases(
    params?: {
      direction_id?: string;
      work_kind?: WorkKind;
      actor_id?: string;
      status?: LeaseStatus;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<LeaseListResponse> {
    const qs = buildQuery({
      direction_id: params?.direction_id,
      work_kind: params?.work_kind,
      actor_id: params?.actor_id,
      status: params?.status,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<LeaseListResponse>('GET', `/api/v1/leases${qs}`, undefined, { signal });
  }

  /**
   * Returns null when the server responds 204 No Content (queue empty).
   */
  async claimLease(
    payload: LeaseClaimRequest,
    options?: RequestOptions,
  ): Promise<LeaseClaimResponse | null> {
    const headers = this.buildHeaders({
      'Content-Type': 'application/json',
      Accept: 'application/json',
    });
    headers.set(
      'Idempotency-Key',
      options?.idempotencyKey ?? generateIdempotencyKey('lease-claim'),
    );

    const response = await this.send('/api/v1/leases/claim', {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      signal: options?.signal,
    });
    if (response.status === 204) {
      return null;
    }
    if (!response.ok) {
      throw await this.parseError(response);
    }
    return (await response.json()) as LeaseClaimResponse;
  }

  async renewLease(
    leaseId: string,
    payload: LeaseRenewRequest,
    signal?: AbortSignal,
  ): Promise<LeaseRenewResponse> {
    return this.requestJson<LeaseRenewResponse>(
      'POST',
      `/api/v1/leases/${encodeURIComponent(leaseId)}/renew`,
      payload,
      { signal },
    );
  }

  async submitLease(
    leaseId: string,
    payload: LeaseSubmitRequest,
    options?: RequestOptions,
  ): Promise<LeaseSubmitResponse> {
    return this.requestJson<LeaseSubmitResponse>(
      'POST',
      `/api/v1/leases/${encodeURIComponent(leaseId)}/submit`,
      payload,
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('lease-submit'),
        signal: options?.signal,
      },
    );
  }

  async releaseLease(
    leaseId: string,
    payload: LeaseReleaseRequest,
    signal?: AbortSignal,
  ): Promise<LeaseReleaseResponse> {
    return this.requestJson<LeaseReleaseResponse>(
      'POST',
      `/api/v1/leases/${encodeURIComponent(leaseId)}/release`,
      payload,
      { signal },
    );
  }

  // ---- Disputes ----

  async openDispute(
    nodeId: string,
    payload: CreateDisputeRequest,
    options?: RequestOptions,
  ): Promise<DisputeResponse> {
    return this.requestJson<DisputeResponse>(
      'POST',
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/disputes`,
      payload,
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('dispute-open'),
        signal: options?.signal,
      },
    );
  }

  async listDisputes(
    params?: {
      direction_id?: string;
      status?: DisputeStatus;
      node_id?: string;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<DisputeListResponse> {
    const qs = buildQuery({
      direction_id: params?.direction_id,
      status: params?.status,
      node_id: params?.node_id,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<DisputeListResponse>('GET', `/api/v1/disputes${qs}`, undefined, {
      signal,
    });
  }

  async getDispute(disputeId: string, signal?: AbortSignal): Promise<DisputeResponse> {
    return this.requestJson<DisputeResponse>(
      'GET',
      `/api/v1/disputes/${encodeURIComponent(disputeId)}`,
      undefined,
      { signal },
    );
  }

  // ---- Activity & Actors (v0.1.1) ----

  async listActivity(
    params?: {
      direction_id?: string;
      actor_id?: string;
      kinds?: ActivityKind[];
      since?: number;
      order?: 'asc' | 'desc';
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<ActivityListResponse> {
    const qs = buildQuery({
      direction_id: params?.direction_id,
      actor_id: params?.actor_id,
      kinds: params?.kinds && params.kinds.length > 0 ? params.kinds.join(',') : undefined,
      since: params?.since,
      order: params?.order,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<ActivityListResponse>('GET', `/api/v1/activity${qs}`, undefined, {
      signal,
    });
  }

  async listActors(
    params?: { direction_id?: string },
    signal?: AbortSignal,
  ): Promise<ActorListResponse> {
    const qs = buildQuery({ direction_id: params?.direction_id });
    return this.requestJson<ActorListResponse>('GET', `/api/v1/actors${qs}`, undefined, { signal });
  }

  // ---- Re-pins ----

  async listRepins(nodeId: string, signal?: AbortSignal): Promise<RepinListResponse> {
    return this.requestJson<RepinListResponse>(
      'GET',
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/repins`,
      undefined,
      { signal },
    );
  }

  async listAllRepins(
    params?: {
      direction_id?: string;
      status?: RepinStatus;
      node_id?: string;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<RepinListResponse> {
    const qs = buildQuery({
      direction_id: params?.direction_id,
      status: params?.status,
      node_id: params?.node_id,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<RepinListResponse>('GET', `/api/v1/repins${qs}`, undefined, {
      signal,
    });
  }

  async requestRepin(
    nodeId: string,
    payload: RepinRequest,
    options?: { idempotencyKey?: string; signal?: AbortSignal },
  ): Promise<RepinResponse> {
    return this.requestJson<RepinResponse>(
      'POST',
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/repins`,
      payload,
      {
        idempotencyKey: options?.idempotencyKey ?? generateIdempotencyKey('repin'),
        signal: options?.signal,
      },
    );
  }

  // ---- Admin Economy, Integrity & Governance ----

  async adminGetReputation(signal?: AbortSignal): Promise<AdminReputationResponse> {
    return this.requestJson<AdminReputationResponse>(
      'GET',
      '/api/v1/admin/reputation',
      undefined,
      { signal },
    );
  }

  async adminListRepLedger(
    params?: {
      sponsor_actor_id?: string;
      kind?: string;
      node_id?: string;
      cursor?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<AdminRepLedgerResponse> {
    const qs = buildQuery({
      sponsor_actor_id: params?.sponsor_actor_id,
      kind: params?.kind,
      node_id: params?.node_id,
      cursor: params?.cursor,
      limit: params?.limit,
    });
    return this.requestJson<AdminRepLedgerResponse>(
      'GET',
      `/api/v1/admin/reputation/ledger${qs}`,
      undefined,
      { signal },
    );
  }

  async adminListRepPairs(
    params?: { limit?: number },
    signal?: AbortSignal,
  ): Promise<AdminRepPairsResponse> {
    const qs = buildQuery({ limit: params?.limit });
    return this.requestJson<AdminRepPairsResponse>(
      'GET',
      `/api/v1/admin/reputation/pairs${qs}`,
      undefined,
      { signal },
    );
  }

  async adminGetCanariesSummary(signal?: AbortSignal): Promise<AdminCanariesSummaryResponse> {
    return this.requestJson<AdminCanariesSummaryResponse>(
      'GET',
      '/api/v1/admin/canaries/summary',
      undefined,
      { signal },
    );
  }

  async adminGetScheduler(signal?: AbortSignal): Promise<AdminSchedulerResponse> {
    return this.requestJson<AdminSchedulerResponse>(
      'GET',
      '/api/v1/admin/scheduler',
      undefined,
      { signal },
    );
  }

  async adminListUsers(
    params?: { invited_by?: string },
    signal?: AbortSignal,
  ): Promise<AdminUserListResponse> {
    const qs = buildQuery({ invited_by: params?.invited_by });
    return this.requestJson<AdminUserListResponse>(
      'GET',
      `/api/v1/admin/users${qs}`,
      undefined,
      { signal },
    );
  }

  adminOverview(signal?: AbortSignal): Promise<AdminOverviewResponse> {
    return this.requestJson('GET', '/api/v1/admin/overview', undefined, { signal });
  }

  adminListUserTokens(actorId: string, signal?: AbortSignal): Promise<{ items: PersonalToken[] }> {
    return this.requestJson('GET', `/api/v1/admin/users/${encodeURIComponent(actorId)}/tokens`, undefined, { signal });
  }

  adminRevokeUserToken(actorId: string, tokenId: string): Promise<void> {
    return this.requestJson('DELETE', `/api/v1/admin/users/${encodeURIComponent(actorId)}/tokens/${encodeURIComponent(tokenId)}`);
  }

  adminRevokeInvite(inviteId: string): Promise<void> {
    return this.requestJson('DELETE', `/api/v1/admin/invites/${encodeURIComponent(inviteId)}`);
  }

  async adminDisableUser(
    actorId: string,
    signal?: AbortSignal,
  ): Promise<AdminDisableUserResponse> {
    return this.requestJson<AdminDisableUserResponse>(
      'POST',
      `/api/v1/admin/users/${encodeURIComponent(actorId)}/disable`,
      undefined,
      { signal },
    );
  }

  async adminListInvites(
    params?: { created_by?: string },
    signal?: AbortSignal,
  ): Promise<AdminInviteListResponse> {
    const qs = buildQuery({ created_by: params?.created_by });
    return this.requestJson<AdminInviteListResponse>(
      'GET',
      `/api/v1/admin/invites${qs}`,
      undefined,
      { signal },
    );
  }
}
