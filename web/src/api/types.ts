/**
 * Strict TypeScript wire contracts for AVGRS REST API v0.1 + v0.1.1 observability.
 * Mirrors `src/avgrs/protocol/schemas.py` and `src/avgrs/protocol/errors.py`.
 */

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonObject
  | JsonValue[];

export interface JsonObject {
  [key: string]: JsonValue;
}

// ---------------------------------------------------------------------------
// Protocol Enums
// ---------------------------------------------------------------------------

export type NodeStage =
  | 'PROPOSAL'
  | 'VERIFIED'
  | 'EVIDENCED'
  | 'ACCEPTED'
  | 'REJECTED'
  | 'EXPIRED';

export type BaseNodeStage = Exclude<NodeStage, 'EXPIRED'>;

export type LineageKind = 'NOVEL' | 'EXPLOIT' | 'COMBINED';

export type GateType = 'SEMANTIC' | 'EVIDENCE' | 'ACCEPTANCE' | 'DISPUTE' | 'REPIN';

export type EventKind =
  | 'NODE_CREATED'
  | 'STAGE_ADVANCED'
  | 'NODE_REJECTED'
  | 'TX_VOIDED'
  | 'PARENT_REPINNED';

export type InformationalRelation =
  | 'REVISES'
  | 'PORTED_FROM'
  | 'SUPPORTS'
  | 'CONTRADICTS';

export type MetricOrder = 'asc' | 'desc';

export type MetricAggregation = 'median' | 'mean' | 'min' | 'max';

export type DirectionStatus =
  | 'PENDING_APPROVAL'
  | 'ACTIVE'
  | 'DENIED'
  | 'ARCHIVED';

export type WorkKind =
  | 'SEMANTIC_AUDIT'
  | 'EVIDENCE_RUN'
  | 'ACCEPTANCE_REVIEW'
  | 'DISPUTE_REVIEW'
  | 'REPIN_REVIEW';

export type RepinStatus =
  | 'OPEN'
  | 'APPROVED'
  | 'DENIED'
  | 'EXPIRED'
  | 'SUPERSEDED';

export type DisputeStatus =
  | 'OPEN'
  | 'DISMISSED'
  | 'EXPIRED'
  | 'SUPERSEDED'
  | 'UPHELD_ROLLBACK'
  | 'UPHELD_KILL';

export type GateSubmitOutcome = 'PENDING' | 'COMMIT';

export type AuditVerdict = 'PASS' | 'FAIL';

export type DisputeVerdict = 'DISMISS' | 'UPHOLD_ROLLBACK' | 'UPHOLD_KILL';

export type LineageDirection = 'ancestors' | 'descendants' | 'both';

export type LeaseStatus = 'active' | 'completed' | 'invalidated' | 'expired';

export type ActivityKind =
  | 'node_event'
  | 'attestation'
  | 'dispute'
  | 'lease'
  | 'direction_event'
  | 'friction';

export type FrictionKind = 'http_error' | 'lease_released';

export type DirectionEventKind =
  | 'CREATED'
  | 'APPROVED'
  | 'DENIED'
  | 'ARCHIVED'
  | 'CONFIG_UPDATED';

export type ApiErrorCode =
  | 'UNAUTHORIZED'
  | 'FORBIDDEN'
  | 'RATE_LIMITED'
  | 'NOT_FOUND'
  | 'SCHEMA_VALIDATION_FAILED'
  | 'INVALID_LINEAGE'
  | 'PARENT_NOT_ACCEPTED'
  | 'PARENT_TAINTED'
  | 'DIRECTION_NOT_ACTIVE'
  | 'STAGE_EXPIRED'
  | 'APPEAL_COOLDOWN_ACTIVE'
  | 'VOID_LIMIT_REACHED'
  | 'STAGE_INVALIDATED'
  | 'LEASE_EXPIRED'
  | 'SELF_ATTESTATION_FORBIDDEN'
  | 'ARTIFACT_HASH_MISMATCH'
  | 'ARTIFACT_SIZE_EXCEEDED'
  | 'ARTIFACT_MEDIA_TYPE_MISMATCH'
  | 'IDEMPOTENCY_CONFLICT'
  | 'INVALID_TRANSITION'
  | 'INVALID_POLICY'
  | 'INVALID_POINTER'
  | 'INVALID_EXTERNAL_REF'
  | 'INVALID_EVENT_LOG'
  | 'INVALID_CLAIM_TOKEN'
  | 'IMMUTABLE_FIELD'
  | 'INTERNAL_ERROR';

// ---------------------------------------------------------------------------
// Error Envelope
// ---------------------------------------------------------------------------

export interface ErrorBody {
  code: ApiErrorCode | string;
  message: string;
  details: JsonObject;
}

export interface ErrorEnvelope {
  error: ErrorBody;
}

// ---------------------------------------------------------------------------
// Common Reusable Types
// ---------------------------------------------------------------------------

export interface StageTTLs {
  proposal_sec: number;
  verified_sec: number;
  evidenced_sec: number;
}

export interface ArtifactSlotSpec {
  name: string;
  media_type: string;
  max_bytes: number;
  required: boolean;
  description?: string;
}

export interface ExecutionProfile {
  runner_type: string;
  input_slots: ArtifactSlotSpec[];
  evidence_schema: JsonObject;
  output_slots: ArtifactSlotSpec[];
}

export interface IndexedMetricSpec {
  pointer: string;
  order: MetricOrder;
  aggregation?: MetricAggregation;
}

export interface AcceptanceCriteria {
  mode?: 'REVIEWER_LEASE';
  [key: string]: JsonValue | undefined;
}

export interface ArtifactRef {
  slot: string;
  sha256: string;
  media_type: string;
  size_bytes: number;
}

export interface ArtifactMetadata {
  sha256: string;
  media_type: string;
  size_bytes: number;
  created_at: number;
}

export interface PinnedParent {
  parent_node_id: string;
  parent_tx_id: string;
}

export interface ProposalInformationalEdgeInput {
  target_node_id: string;
  relation: 'REVISES' | 'PORTED_FROM';
  target_tx_id?: string | null;
}

export interface AcceptanceInformationalEdgeInput {
  target_node_id: string;
  relation: 'SUPPORTS' | 'CONTRADICTS';
  target_tx_id?: string | null;
}

export interface InformationalEdgeRecord {
  edge_id?: string;
  source_node_id: string;
  source_direction_id: string;
  target_node_id: string;
  target_direction_id: string;
  relation: InformationalRelation;
  source_tx_id: string;
  target_tx_id: string | null;
  active: boolean;
}

export interface StructuralEdgeRecord {
  parent_node_id: string;
  parent_tx_id: string;
  child_node_id: string;
  direction_id: string;
  lineage_kind: LineageKind;
  pin_valid: boolean;
}

export interface DisputesSummary {
  open_count: number;
  contested_tx_ids: string[];
  distinct_challenger_count?: number;
  oldest_dispute_age_sec?: number | null;
}

export interface BrokenPin {
  node_id: string;
  parent_node_id: string;
  parent_tx_id: string;
}

export interface TaintReport {
  tainted: boolean;
  broken_pins: BrokenPin[];
}

export interface RedoStackMetadata {
  depth: number;
  void_depth: number;
  total_voids: number;
  last_void_tx_id: string | null;
  voided_tx_ids: string[];
}

export interface EvidenceAttestation {
  attestation_id?: string;
  actor_id?: string;
  evidence_payload: JsonObject;
  output_artifacts: ArtifactRef[];
  receipt?: JsonObject | null;
  submitted_at: number;
  attempt_epoch?: number;
}

// ---------------------------------------------------------------------------
// Node Events (Discriminated Union)
// ---------------------------------------------------------------------------

export interface NodeCreatedEvent {
  kind: 'NODE_CREATED';
  seq: 1;
  tx_id: string;
  timestamp: number;
  actor_id?: string;
  node_id: string;
  direction_id: string;
  lineage_kind: LineageKind;
  parents: PinnedParent[];
  payload_hash: string;
  input_artifacts: ArtifactRef[];
  stage_ttl_sec: number | null;
}

export interface StageAdvancedEvent {
  kind: 'STAGE_ADVANCED';
  seq: number;
  tx_id: string;
  timestamp: number;
  actor_id?: string;
  from_stage: 'PROPOSAL' | 'VERIFIED' | 'EVIDENCED';
  to_stage: 'VERIFIED' | 'EVIDENCED' | 'ACCEPTED';
  gate: 'SEMANTIC' | 'EVIDENCE' | 'ACCEPTANCE';
  gate_receipt_hash: string;
  artifact_refs: ArtifactRef[];
  stage_ttl_sec: number | null;
}

export interface NodeRejectedEvent {
  kind: 'NODE_REJECTED';
  seq: number;
  tx_id: string;
  timestamp: number;
  actor_id?: string;
  from_stage: BaseNodeStage;
  gate: 'SEMANTIC' | 'ACCEPTANCE' | 'DISPUTE';
  reason_code: string;
  gate_receipt_hash: string;
}

export interface TxVoidedEvent {
  kind: 'TX_VOIDED';
  seq: number;
  tx_id: string;
  timestamp: number;
  actor_id?: string;
  target_tx_id: string;
  reason_code: string;
  gate_receipt_hash: string;
  cooldown_sec: number | null;
  restored_stage_ttl_sec: number | null;
}

export interface ParentRepinnedEvent {
  kind: 'PARENT_REPINNED';
  seq: number;
  tx_id: string;
  timestamp: number;
  actor_id?: string;
  parent_node_id: string;
  old_parent_tx_id: string;
  new_parent_tx_id: string;
  gate: 'REPIN';
  gate_receipt_hash: string;
}

export type NodeEvent =
  | NodeCreatedEvent
  | StageAdvancedEvent
  | NodeRejectedEvent
  | TxVoidedEvent
  | ParentRepinnedEvent;

// ---------------------------------------------------------------------------
// Directions
// ---------------------------------------------------------------------------

export interface CreateDirectionRequest {
  direction_id?: string;
  title: string;
  description?: string;
  hypothesis_schema: JsonObject;
  verification_rubric: JsonObject | string;
  execution_profile: ExecutionProfile;
  acceptance_criteria: AcceptanceCriteria;
  indexed_metrics?: Record<string, IndexedMetricSpec>;
  supersedes_direction_id?: string | null;
  stage_ttls: StageTTLs;
  appeal_cooldown_sec?: number;
  dispute_ttl?: number;
  max_void_depth?: number;
  max_voids_per_node?: number;
  max_concurrent_leases?: number;
  max_lease_ttl?: number;
  required_evidence_count?: number;
  max_structural_parents?: number;
  allow_self_attestation?: boolean;
  role_separation_mode?: 'NONE' | 'DOER_CHECKER' | 'STRICT_NODE';
  proposer_can_evidence?: boolean;
  required_acceptance_count?: 1 | 2;
  credit_settlement_mode?: 'ON_TERMINAL' | 'TIMER_WITH_CLAWBACK';
  rejected_unseal_delay_sec?: number;
  blind_redacted_pointers?: string[];
  blind_review_leases?: boolean;
  metadata?: JsonObject;
}

export interface DirectionLifecycleActionRequest {
  reason?: string;
}

/**
 * Prospective operational knobs accepted by PATCH /api/v1/directions/{id}/config.
 * Note: required_evidence_count, max_void_depth, max_structural_parents, and
 * allow_self_attestation are immutable after creation (MUTABLE_DIRECTION_CONFIG_FIELDS).
 */
export interface UpdateDirectionConfigRequest {
  stage_ttls?: StageTTLs;
  appeal_cooldown_sec?: number;
  dispute_ttl?: number;
  max_voids_per_node?: number;
  max_concurrent_leases?: number;
  max_lease_ttl?: number;
  description?: string;
  metadata?: JsonObject;
}

export interface DirectionResponse {
  direction_id: string;
  status: DirectionStatus;
  title: string;
  description: string;
  created_by: string;
  created_at: number;
  updated_at: number;
  supersedes_direction_id: string | null;
  hypothesis_schema: JsonObject;
  verification_rubric: JsonObject | string;
  execution_profile: ExecutionProfile;
  acceptance_criteria: AcceptanceCriteria;
  indexed_metrics: Record<string, IndexedMetricSpec>;
  stage_ttls: StageTTLs;
  appeal_cooldown_sec: number;
  dispute_ttl: number;
  max_void_depth: number;
  max_voids_per_node: number;
  max_concurrent_leases: number;
  max_lease_ttl: number;
  required_evidence_count: number;
  max_structural_parents: number;
  allow_self_attestation: boolean;
  role_separation_mode?: 'NONE' | 'DOER_CHECKER' | 'STRICT_NODE';
  proposer_can_evidence?: boolean;
  required_acceptance_count?: 1 | 2;
  credit_settlement_mode?: 'ON_TERMINAL' | 'TIMER_WITH_CLAWBACK';
  rejected_unseal_delay_sec?: number;
  blind_redacted_pointers?: string[];
  blind_review_leases?: boolean;
  metadata: JsonObject;
}

export interface CursorPage<T> {
  items: T[];
  next_cursor: string | null;
}

export type DirectionListResponse = CursorPage<DirectionResponse>;

// ---------------------------------------------------------------------------
// Nodes, Graph, Frontier, Lineage, Edges, ExternalRefs
// ---------------------------------------------------------------------------

export interface CreateNodeRequest {
  lineage_kind: LineageKind;
  parents: PinnedParent[];
  payload: JsonObject;
  input_artifacts?: ArtifactRef[];
  informational_edges?: ProposalInformationalEdgeInput[];
  external_refs?: string[];
}

export interface NodeSummary {
  node_id: string;
  direction_id: string;
  lineage_kind: LineageKind;
  parents: PinnedParent[];
  effective_parents?: PinnedParent[];
  payload_hash: string;
  base_stage: BaseNodeStage;
  effective_stage: NodeStage;
  head_tx_id: string;
  tainted: boolean;
  disputes: DisputesSummary;
  active_lease_count: number;
  max_concurrent_leases: number;
  stage_deadline: number | null;
  cooldown_until: number | null;
  metrics: Record<string, number>;
  created_by: string;
  created_at: number;
}

export type NodeListResponse = CursorPage<NodeSummary>;
export type FrontierResponse = CursorPage<NodeSummary>;

export interface GraphNodeSummary {
  node_id: string;
  direction_id: string;
  lineage_kind: LineageKind;
  effective_stage: NodeStage;
  head_tx_id: string;
  tainted: boolean;
  disputes: DisputesSummary;
  metrics: Record<string, number>;
  created_at: number;
  active_lease_count?: number;
  max_concurrent_leases?: number;
}

export interface DirectionGraphResponse {
  direction_id: string;
  generated_at: number;
  nodes: GraphNodeSummary[];
  structural_edges: StructuralEdgeRecord[];
  informational_edges: InformationalEdgeRecord[];
}

export interface NodeDetailResponse {
  node_id: string;
  direction_id: string;
  lineage_kind: LineageKind;
  parents: PinnedParent[];
  effective_parents?: PinnedParent[];
  payload: JsonObject;
  payload_hash: string;
  input_artifacts: ArtifactRef[];
  output_artifacts: ArtifactRef[];
  evidence_attestations: EvidenceAttestation[];
  base_stage: BaseNodeStage;
  effective_stage: NodeStage;
  head_tx_id: string;
  active_chain: NodeEvent[];
  redo_stack: RedoStackMetadata;
  tainted: boolean;
  taint_report: TaintReport;
  disputes: DisputesSummary;
  metrics: Record<string, number>;
  informational_edges: InformationalEdgeRecord[];
  external_refs: string[];
  active_lease_count: number;
  max_concurrent_leases: number;
  stage_deadline: number | null;
  cooldown_until: number | null;
  created_by: string;
  created_at: number;
}

export interface NodeEventsResponse {
  node_id: string;
  direction_id: string;
  events: NodeEvent[];
}

export interface SubgraphRequest {
  seed_node_ids: string[];
  depth?: number;
  include_informational?: boolean;
  include_cross_direction?: boolean;
}

export interface SubgraphResponse {
  seed_node_ids: string[];
  nodes: GraphNodeSummary[];
  structural_edges: StructuralEdgeRecord[];
  informational_edges: InformationalEdgeRecord[];
}

export type EdgeListResponse = CursorPage<InformationalEdgeRecord>;

export interface ExternalRefNodeHit {
  node_id: string;
  direction_id: string;
  effective_stage: NodeStage;
  tainted: boolean;
  created_at: number;
}

export interface ExternalRefLookupResponse {
  canonical_uri: string;
  items: ExternalRefNodeHit[];
  next_cursor: string | null;
}

// ---------------------------------------------------------------------------
// Leases (v0.1 write operations + v0.1.1 read list)
// ---------------------------------------------------------------------------

export interface LeaseClaimRequest {
  work_kind: WorkKind;
  worker_id: string;
  direction_ids?: string[] | null;
  runner_types?: string[] | null;
  exclude_disputed?: boolean;
  requested_ttl_sec?: number | null;
}

export interface LeaseClaimResponse {
  lease_id: string;
  claim_token: string;
  work_kind: WorkKind;
  direction_id: string;
  node_id: string;
  dispute_id: string | null;
  pinned_tx_id: string;
  lease_until: number;
  opaque_work_id?: string;
  payload?: JsonObject;
  node: NodeDetailResponse | Pick<NodeDetailResponse, 'direction_id' | 'input_artifacts' | 'payload' | 'stage_deadline'>;
  artifacts: ArtifactRef[];
  disputes: DisputesSummary;
  dispute: DisputeResponse | null;
  repin?: RepinResponse | null;
}

export interface LeaseRenewRequest {
  claim_token: string;
  extend_sec?: number | null;
}

export interface LeaseRenewResponse {
  lease_id: string;
  lease_until: number;
  pinned_tx_id: string;
}

export interface SemanticAuditSubmission {
  claim_token: string;
  verdict: AuditVerdict;
  rubric_receipt: JsonObject;
  reason_code?: string | null;
}

export interface EvidenceRunSubmission {
  claim_token: string;
  evidence_payload: JsonObject;
  output_artifacts?: ArtifactRef[];
  receipt?: JsonObject | null;
}

export interface AcceptanceReviewSubmission {
  claim_token: string;
  verdict: AuditVerdict;
  review_receipt: JsonObject;
  rejection_scope?: 'EMPIRICAL_FAILURE' | 'HYPOTHESIS_INVALID' | 'EVIDENCE_INVALID' | 'HYPOTHESIS_AND_EVIDENCE_INVALID';
  fault_attestation_indices?: number[];
  reason_code?: string | null;
  informational_edges?: AcceptanceInformationalEdgeInput[];
}

export interface DisputeReviewSubmission {
  claim_token: string;
  verdict: DisputeVerdict;
  reason_code: string;
  adjudication_receipt: JsonObject;
  dismissal_kind?: 'GOOD_FAITH' | 'FRIVOLOUS';
}

export interface RepinReviewSubmission {
  claim_token: string;
  verdict: AuditVerdict;
  target_parent_node_id: string;
  old_parent_tx_id: string;
  new_parent_tx_id: string;
  diff_receipt: JsonObject;
  reason_code?: string;
}

export type LeaseSubmitRequest =
  | SemanticAuditSubmission
  | EvidenceRunSubmission
  | AcceptanceReviewSubmission
  | DisputeReviewSubmission
  | RepinReviewSubmission;

export interface LeaseSubmitResponse {
  gate_outcome: GateSubmitOutcome;
  tx_ids: string[];
  effective_stage: NodeStage;
  attestation_id?: string | null;
  submission_ref?: string | null;
  dispute_status?: DisputeStatus | null;
}

export interface LeaseReleaseRequest {
  claim_token: string;
  reason: string;
  retry_after_sec?: number;
}

export interface LeaseReleaseResponse {
  lease_id: string;
  released: boolean;
  available_at: number;
}

// ---------------------------------------------------------------------------
// Disputes, Health & Dev Test Clock
// ---------------------------------------------------------------------------

export interface CreateDisputeRequest {
  target_tx_id: string;
  reason_code: string;
  rationale: string;
  evidence_artifacts?: ArtifactRef[];
}

export interface DisputeResponse {
  dispute_id: string;
  direction_id: string;
  node_id: string;
  target_tx_id: string;
  status: DisputeStatus;
  reason_code: string;
  rationale: string;
  evidence_artifacts: ArtifactRef[];
  opened_by?: string;
  opened_at: number;
  expires_at: number;
  resolved_by: string | null;
  resolved_at: number | null;
  resolution_tx_ids: string[];
  resolution_reason_code: string | null;
}

export type DisputeListResponse = CursorPage<DisputeResponse>;

export interface HealthResponse {
  status: 'ok';
  protocol_version: string;
  schema_version: string;
  test_clock_enabled: boolean;
}

export interface TestClockResponse {
  now: number;
}

export interface TestClockAdvanceRequest {
  seconds: number;
}

export interface TestClockAdvanceResponse {
  now: number;
  advanced_by: number;
}

// ---------------------------------------------------------------------------
// Re-pins
// ---------------------------------------------------------------------------

export interface RepinRequest {
  parent_node_id: string;
  old_parent_tx_id: string;
  new_parent_tx_id: string;
  rationale: string;
}

export interface RepinResponse {
  repin_id: string;
  node_id: string;
  direction_id: string;
  parent_node_id: string;
  old_parent_tx_id: string;
  new_parent_tx_id: string;
  child_head_tx_id: string;
  requested_by: string;
  rationale: string;
  created_at: number;
  expires_at: number;
  status: RepinStatus;
  resolved_at: number | null;
  resolved_by: string | null;
  resolution_tx_id: string | null;
  reason_code: string | null;
}

export interface RepinListResponse {
  items: RepinResponse[];
  next_cursor: string | null;
}

// ---------------------------------------------------------------------------
// Self Reputation (GET /api/v1/me/reputation)
// ---------------------------------------------------------------------------

export interface ReputationResponse {
  sponsor_actor_id: string;
  rep: number | null;
  available_rep?: number | null;
  locked_rep?: number | null;
  epoch_gain?: number | null;
  epoch_gain_cap?: number | null;
  cooldown_until?: number | null;
}

// ---------------------------------------------------------------------------
// Admin Endpoints (/api/v1/admin/*)
// ---------------------------------------------------------------------------

export interface AdminReputationSponsor {
  sponsor_actor_id: string;
  rep: number;
  pending_rep?: number;
  next_settlement_at?: number | null;
  locked_rep: number;
  available_rep: number;
  epoch_gain: number;
  cooldown_until: number | null;
  dismissal_streak: number;
  created_at: number;
  updated_at: number;
}

export interface AdminReputationResponse {
  reputation_config: JsonObject | null;
  scheduler_config: JsonObject | null;
  epoch_id: number | null;
  sponsors: AdminReputationSponsor[];
}

export interface RepLedgerEntry {
  id: number;
  sponsor_actor_id: string;
  kind: string;
  node_id: string | null;
  tx_id: string | null;
  gate: string | null;
  attestation_id: string | null;
  delta: number;
  actual_slashed: number;
  settle_at: number | null;
  ref_event_id: number | null;
  created_at: number;
  cause_tx_id: string | null;
}

export interface AdminRepLedgerResponse {
  items: RepLedgerEntry[];
  next_cursor: string | null;
}

export interface ActorPairStat {
  sponsor_a: string;
  sponsor_b: string;
  count: number;
  window_ts: number;
}

export interface AdminRepPairsResponse {
  epoch_id: number | null;
  items: ActorPairStat[];
}

export interface CanaryDirectionSummary {
  direction_id: string;
  registered_count: number;
  active_count: number;
  inactive_count: number;
}

export interface AdminCanariesSummaryResponse {
  total_registered: number;
  total_active: number;
  total_canary_slashes: number;
  total_canary_credits: number;
  by_direction: CanaryDirectionSummary[];
}

export interface WorkAssignmentSummary {
  item_id: string;
  work_kind: WorkKind;
  slot_idx: number;
  assigned_sponsor_id: string;
  opaque_work_id: string;
  assigned_at: number;
  expires_at: number;
  status: string;
}

export interface RollbackExclusionSummary {
  node_id: string;
  tx_id: string;
  sponsor_actor_id: string;
}

export interface PendingQuorumReviewer {
  actor_id: string;
  verdict: string;
  created_at: number;
}

export interface PendingQuorumEntry {
  node_id: string;
  direction_id: string;
  pinned_tx_id: string;
  required_acceptance_count: number;
  votes_count: number;
  pass_count: number;
  fail_count: number;
  reviewers: PendingQuorumReviewer[];
}

export interface AdminSchedulerResponse {
  assignments: WorkAssignmentSummary[];
  rollback_exclusions: RollbackExclusionSummary[];
  pending_quorum: PendingQuorumEntry[];
}

export interface AdminUserSummary {
  actor_id: string;
  display_name: string;
  roles: string[];
  admin_direction_ids: string[];
  invited_by: string | null;
  invited_count: number;
  active_token_count: number;
  created_at: number;
  disabled_at: number | null;
  last_active_at?: number | null;
  storage_bytes?: number;
}

export interface AdminUserListResponse {
  total_users: number;
  active_users: number;
  disabled_users: number;
  users: AdminUserSummary[];
}

export interface AdminDisableUserResponse {
  actor_id: string;
  disabled_at: number;
}

export type AdminInviteStatus = 'active' | 'used' | 'expired' | 'revoked';

export interface AdminInviteSummary {
  invite_id?: string;
  created_at?: number | null;
  revoked_at?: number | null;
  label: string;
  roles: string[];
  created_by: string | null;
  existing_actor_id: string | null;
  used_by_actor_id: string | null;
  expires_at: number;
  used_at: number | null;
  status: AdminInviteStatus;
}

export interface AdminInviteListResponse {
  invites: AdminInviteSummary[];
}

export interface AdminAction {
  actor_id: string;
  operation: string;
  target: string;
  result: string;
  timestamp: number;
}

export interface AdminOverviewResponse {
  total_users: number;
  active_users: number;
  disabled_users: number;
  active_leases: number;
  pending_invites: number;
  storage_bytes: number;
  server_version: string;
  warnings: string[];
  recent_actions: AdminAction[];
}

// ---------------------------------------------------------------------------
// Test-Clock Fixtures (Dev/Test only)
// ---------------------------------------------------------------------------

export interface TestReputationRequest {
  sponsor_actor_id: string;
  rep: number;
  created_at?: number;
}

export interface TestReputationResponse {
  sponsor_actor_id: string;
  rep: number;
  created_at: number;
}

export interface TestCanaryRequest {
  direction_id: string;
  payload: JsonObject;
  expected_verdict: AuditVerdict;
}

export interface TestCanaryResponse {
  canary_id: string;
  direction_id: string;
  expected_verdict: AuditVerdict;
}

// ---------------------------------------------------------------------------
// v0.1.1 Authenticated Observability & Audit Wire Contracts
// ---------------------------------------------------------------------------

export interface MeResponse {
  actor_id: string;
  roles: string[];
  admin_direction_ids: string[];
}

export interface ExternalRefSummary {
  canonical_uri: string;
  node_count: number;
  direction_ids: string[];
}

export type ExternalRefIndexItem = ExternalRefSummary;
export type ExternalRefListResponse = CursorPage<ExternalRefSummary>;

/**
 * Read-only lease summary from GET /api/v1/leases.
 * SECURITY INVARIANT: `claim_token` is never present in read responses.
 */
export interface LeaseSummary {
  lease_id: string;
  work_kind: WorkKind;
  direction_id: string;
  node_id: string;
  dispute_id: string | null;
  pinned_tx_id: string;
  actor_id: string;
  worker_id: string;
  claimed_at: number;
  lease_until: number;
  stage_deadline: number | null;
  invalidated_at: number | null;
  completed: boolean;
  status: LeaseStatus;
}

export type LeaseListResponse = CursorPage<LeaseSummary>;

export interface ActivityItem {
  id: string;
  timestamp: number;
  kind: ActivityKind;
  actor_id: string | null;
  direction_id: string | null;
  node_id: string | null;
  lease_id: string | null;
  dispute_id: string | null;
  summary: string;
  details: JsonObject;
}

export type ActivityListResponse = CursorPage<ActivityItem>;

export interface ActorSummary {
  actor_id: string;
  event_count: number;
  lease_count: number;
  attestation_count: number;
  dispute_count: number;
  friction_count: number;
  last_seen_at: number | null;
}

export interface ActorListResponse {
  items: ActorSummary[];
}

// ---------------------------------------------------------------------------
// Live SSE Stream Payloads (GET /api/v1/events/stream)
// ---------------------------------------------------------------------------

export interface DomainSsePayload {
  event_type: string;
  timestamp: number;
  direction_id: string | null;
  node_id: string | null;
  tx_ids: string[];
  payload: JsonObject;
}

export interface FrictionSsePayload {
  id: string;
  timestamp: number;
  kind: FrictionKind;
  actor_id: string;
  method: string;
  path: string;
  status_code: number;
  error_code: string | null;
  message: string;
  direction_id: string | null;
  node_id: string | null;
  lease_id: string | null;
  retry_after_sec?: number | null;
}

export type SseEvent =
  | { type: 'domain'; data: DomainSsePayload }
  | { type: 'friction'; data: FrictionSsePayload };
