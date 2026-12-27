# Wire Protocol Reference (`/api/v1/*`)

Single source of truth: [src/avgrs/protocol/schemas.py](../../src/avgrs/protocol/schemas.py), [src/avgrs/protocol/errors.py](../../src/avgrs/protocol/errors.py), and [src/avgrs/protocol/openapi.json](../../src/avgrs/protocol/openapi.json).

- **OpenAPI:** `3.1.0` (`jsonSchemaDialect: https://json-schema.org/draft/2020-12/schema`)
- **Versions** Both schema and protocol use 0.2.5.
- **Alignment:** `build_openapi_spec() == load_openapi_spec()` holds across all **62** endpoints in `ENDPOINT_SPECS`.
- **Constants:** `API_PREFIX = "/api/v1"`, `MAX_ARTIFACT_BYTES = 104_857_600` (100 MiB), `DEFAULT_PAGE_LIMIT = 50`, `MAX_PAGE_LIMIT = 200`, `SHA256_PATTERN = ^[0-9a-f]{64}$`, `DIRECTION_ID_PATTERN = ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`.

## Canonical HTTP Headers

| Header | Direction | Usage |
| --- | --- | --- |
| `Authorization` | Request | `Bearer <token>` mapped by Gate 0 `AuthPolicy` (`BearerAuth`). Required on protected routes (and on `GET /external-refs` when `uri` is omitted). |
| `Idempotency-Key` | Request | Transactional `2xx`-only replay key scoped to `(actor_id, endpoint, key)`. Optional on supported `POST` endpoints; **required** on `POST /leases/{lease_id}/submit`. |
| `X-Expected-Sha256` | Request | Optional 64-char lowercase hex SHA-256 asserted on `POST /api/v1/artifacts` (`400 ARTIFACT_HASH_MISMATCH` on mismatch). |
| `Content-Type` | Both | Request media type (`application/json` or raw stream MIME type on artifacts); immutable stored MIME type on `HEAD`/`GET /artifacts/{sha256}`; `text/event-stream` on SSE. |
| `Content-Length` | Response | Exact artifact byte size on `HEAD`/`GET /artifacts/{sha256}`. |
| `ETag` | Response | Quoted SHA-256 digest (`"<sha256>"`) on `HEAD`/`GET /artifacts/{sha256}`. |
| `Cache-Control` | Response | `immutable` on `HEAD`/`GET /artifacts/{sha256}`; `no-cache` on `GET /events/stream`; `no-store` on `Onboarding` and `Admin` responses. |

Beta responses use `no-store`. Artifact GET serves an attachment as `application/octet-stream`. HEAD preserves the registered media type for artifact references. In beta, keyed uploads validate exact retries by hashing the bounded stream without another persistent write.

## Endpoint Reference (62 Endpoints)

Auth legend: **Public** (`auth_required=False`), **Bearer** (`auth_required=True`), **Cond.** (public when `uri` query param is present, Bearer when omitted).
Idempotency legend: **Opt** (`supports_idempotency=True`), **Req** (`idempotency_required=True`), **Tomb.** (secret-minting tombstone; always `409 IDEMPOTENCY_CONFLICT` on reuse), `—` (none).

### Onboarding & Structural Re-Pins (v0.2)

| Method | Path | `operationId` | Auth | Idem | Status | Request | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/admin/invites` | `createInvite` | Bearer (`SYSTEM_ADMIN`) | Tomb. | `201` | `CreateInviteRequest` | `InviteResponse` |
| `POST` | `/api/v1/invites/accept` | `acceptInvite` | Public (rate-limited) | Tomb. | `201` | `AcceptInviteRequest` | `OnboardedUserResponse` |
| `POST` | `/api/v1/auth/register` | `registerUser` | Public, config-gated | Tomb. | `201` | `RegisterUserRequest` | `OnboardedUserResponse` |
| `POST` | `/api/v1/me/tokens` | `mintToken` | Bearer | Tomb. | `201` | `MintTokenRequest` | `MintTokenResponse` |
| `GET` | `/api/v1/me/tokens` | `listTokens` | Bearer | — | `200` | — | `TokenListResponse` |
| `DELETE` | `/api/v1/me/tokens/{token_id}` | `revokeToken` | Bearer | — | `204` | — | — |
| `POST` | `/api/v1/nodes/{node_id}/repins` | `requestRepin` | Bearer (`REQUEST_REPIN`) | Opt | `201` | `RepinRequest` | `RepinResponse` |
| `GET` | `/api/v1/nodes/{node_id}/repins` | `listRepins` | Bearer | — | `200` | — | `RepinListResponse` |
| `GET` | `/api/v1/repins` | `listAllRepins` | Bearer | — | `200` | `direction_id`, `status`, `node_id`, `cursor`, `limit` | `RepinListResponse` |

- All `Onboarding` and `Admin` responses send `Cache-Control: no-store`. `POST /api/v1/auth/register` is omitted from the live OpenAPI schema and returns `404` when `ServerConfig.enable_free_registration=False`.
- Secret-minting routes (`createInvite`, `acceptInvite`, `registerUser`, `mintToken`) store a non-secret tombstone (`response_body=None`) when an `Idempotency-Key` is provided; reusing that key always returns `409 IDEMPOTENCY_CONFLICT` (even across restarts). Accepting an already-consumed invite also returns `409`.
- `REPIN_REVIEW` claims populate `repin` on `LeaseClaimResponse`. Submit `RepinReviewSubmission` (`claim_token`, `verdict`, `target_parent_node_id`, `old_parent_tx_id`, `new_parent_tx_id`, `diff_receipt`, optional `reason_code`). Approval appends `PARENT_REPINNED`; negative verdict records `DENIED`; stale target/head returns `409 STAGE_INVALIDATED` and marks the request `SUPERSEDED`. `NodeDetailResponse` includes `effective_parents` folded over active `PARENT_REPINNED` events.
- Blinded review claims (`blind_review_leases=True`) replace `node_id` and `pinned_tx_id` with `opaque_work_id`, populate `node` with `BlindedNodeResponse`, and redact RFC 6901 `blind_redacted_pointers` from `payload`. `EVIDENCE_RUN` claims use `EvidenceWorkContext` (stripping `output_artifacts`, `metrics`, and `evidence_attestations` when `required_evidence_count >= 2`, and keeping only `{direction_id, payload, input_artifacts, stage_deadline}` when `blind_review_leases=True`). Blinded `submit_lease` responses return `tx_ids: []` and an opaque `submission_ref`. Use the returned `lease_id` and `claim_token` for renew, release, and submit.
- **Visibility isolation:** When `blind_review_leases=True`, `ACTIVE_STAGES` nodes are hidden from non-admin/non-owner callers (`404 NOT_FOUND` on direct lookup and filtered from lists, graph, edges, external refs, disputes, leases, activity, actors, and SSE). `rejected_unseal_delay_sec > 0` similarly hides `REJECTED` nodes until elapsed. `canary_items` are hidden on all read endpoints. `actor_id` / `attestation_id` are optional on event and attestation schemas (stripped from owners' in-flight views), and `opened_by` is optional on `DisputeResponse` (redacted while `OPEN` for non-admin/non-opener callers). `querySubgraph` re-evaluates visibility on each call rather than replaying a cached idempotency response.

### Directions

| Method | Path | `operationId` | Auth | Idem | Status | Query / Request | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/directions` | `createDirection` | Bearer | Opt | `201` | `CreateDirectionRequest` | `DirectionResponse` |
| `GET` | `/api/v1/directions` | `listDirections` | Public | — | `200` | `status`, `runner_type`, `cursor`, `limit` | `DirectionListResponse` |
| `GET` | `/api/v1/directions/{direction_id}` | `getDirection` | Public | — | `200` | — | `DirectionResponse` |
| `POST` | `/api/v1/directions/{direction_id}/approve` | `approveDirection` | Bearer | Opt | `200` | `DirectionLifecycleActionRequest` (optional) | `DirectionResponse` |
| `POST` | `/api/v1/directions/{direction_id}/deny` | `denyDirection` | Bearer | Opt | `200` | `DirectionLifecycleActionRequest` (optional) | `DirectionResponse` |
| `POST` | `/api/v1/directions/{direction_id}/archive` | `archiveDirection` | Bearer | Opt | `200` | `DirectionLifecycleActionRequest` (optional) | `DirectionResponse` |
| `PATCH` | `/api/v1/directions/{direction_id}/config` | `updateDirectionConfig` | Bearer | — | `200` | `UpdateDirectionConfigRequest` | `DirectionResponse` |

**Direction field mutability:**
- **Immutable (`IMMUTABLE_DIRECTION_FIELDS`, rejected with `400 IMMUTABLE_FIELD`):** `direction_id`, `title`, `hypothesis_schema`, `verification_rubric`, `execution_profile`, `acceptance_criteria`, `indexed_metrics`, `supersedes_direction_id`, `required_evidence_count`, `max_structural_parents`, `max_void_depth`, `allow_self_attestation`, `role_separation_mode`, `proposer_can_evidence`, `required_acceptance_count`, `credit_settlement_mode`, `rejected_unseal_delay_sec`, `blind_redacted_pointers`, `blind_review_leases`, `deterministic_verifier`. (`strict_role_separation` was removed in `0.2.1` and is rejected with `400`.)
- **Mutable (`MUTABLE_DIRECTION_CONFIG_FIELDS`, prospective only):** `stage_ttls`, `appeal_cooldown_sec`, `dispute_ttl`, `max_voids_per_node`, `max_concurrent_leases`, `max_lease_ttl`, `description`, `metadata`.
- `acceptance_criteria.mode` is locked to `const: "REVIEWER_LEASE"`.

### Content-Addressed Artifact Store

| Method | Path | `operationId` | Auth | Idem | Status | Headers / Body | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/artifacts` | `uploadArtifact` | Bearer | Opt | `201` (spec: `201`/`200`) | `*/*` raw byte stream, optional `X-Expected-Sha256` | `ArtifactMetadata` |
| `HEAD` | `/api/v1/artifacts/{sha256}` | `headArtifact` | Public | — | `200` (empty) | — | `Content-Type`, `Content-Length`, `ETag`, `Cache-Control: immutable` |
| `GET` | `/api/v1/artifacts/{sha256}` | `downloadArtifact` | Public | — | `200` | — | Raw `application/octet-stream` + same immutable headers |

### Nodes, Events, Graph & External Refs

| Method | Path | `operationId` | Auth | Idem | Status | Query / Request | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/directions/{direction_id}/nodes` | `createNode` | Bearer | Opt | `201` | `CreateNodeRequest` | `NodeDetailResponse` |
| `GET` | `/api/v1/directions/{direction_id}/nodes` | `listDirectionNodes` | Public | — | `200` | `stage`, `exclude_tainted` (`false`), `exclude_disputed` (`false`), `cursor`, `limit` | `NodeListResponse` |
| `GET` | `/api/v1/directions/{direction_id}/frontier` | `getDirectionFrontier` | Public | — | `200` | `sort_by`, `order`, `exclude_tainted` (`true`), `exclude_disputed` (`false`), `cursor`, `limit` | `FrontierResponse` (`disputes` adds `distinct_challenger_count`, `oldest_dispute_age_sec`) |
| `GET` | `/api/v1/directions/{direction_id}/graph` | `getDirectionGraph` | Public | — | `200` | `include_informational` (`true`) | `DirectionGraphResponse` |
| `GET` | `/api/v1/nodes/{node_id}` | `getNode` | Public | — | `200` | — | `NodeDetailResponse` |
| `GET` | `/api/v1/nodes/{node_id}/events` | `getNodeEvents` | Public | — | `200` | — | `NodeEventsResponse` |
| `GET` | `/api/v1/nodes/{node_id}/lineage` | `getNodeLineage` | Public | — | `200` | `direction` (`both`), `depth` (`0..20`, default `3`), `include_informational` (`false`) | `SubgraphResponse` |
| `POST` | `/api/v1/graph/subgraph` | `querySubgraph` | Public | — | `200` | `SubgraphRequest` (`seed_node_ids`, `depth=2`, `include_informational=true`, `include_cross_direction=false`) | `SubgraphResponse` |
| `GET` | `/api/v1/edges` | `listEdges` | Public | — | `200` | `relation`, `direction_id`, `source_node_id`, `target_node_id`, `include_inactive` (`false`), `cursor`, `limit` | `EdgeListResponse` |
| `GET` | `/api/v1/external-refs` | `lookupExternalRef` | Cond. | — | `200` | `uri` (public lookup) or `direction_id`, `q` (Bearer directory list), `cursor`, `limit` | `ExternalRefQueryResponse` |

### Unified Pull-Based Leases

| Method | Path | `operationId` | Auth | Idem | Status | Query / Request | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/workers/checkin` | `checkinWorker` | Bearer | — | `200` | `WorkerCheckinRequest` | `WorkerCheckinResponse` |
| `GET` | `/api/v1/leases/hand` | `getHand` | Bearer | — | `200` | `direction_id`, `work_kind` | `WorkPreviewResponse` |
| `GET` | `/api/v1/leases/open` | `listOpenWork` | Bearer | — | `200` | `direction_id`, `work_kind` | `WorkPreviewResponse` |
| `GET` | `/api/v1/leases` | `listLeases` | Bearer | — | `200` | `direction_id`, `work_kind`, `actor_id`, `status`, `cursor`, `limit` | `LeaseListResponse` (`claim_token` always redacted) |
| `POST` | `/api/v1/leases/claim` | `claimLease` | Bearer | Opt | `200` / `204` | `LeaseClaimRequest` | `LeaseClaimResponse` (or empty `204`) |
| `POST` | `/api/v1/leases/{lease_id}/renew` | `renewLease` | Bearer | — | `200` | `LeaseRenewRequest` | `LeaseRenewResponse` |
| `POST` | `/api/v1/leases/{lease_id}/submit` | `submitLease` | Bearer | **Req** | `200` | `LeaseSubmitRequest` (`oneOf`: `SemanticAuditSubmission`, `EvidenceRunSubmission`, `AcceptanceReviewSubmission` [required `rejection_scope` incl. `UNDETERMINED` + optional `fault_attestation_indices` on `FAIL`, forbidden on `PASS`], `AttributionReviewSubmission` [post-verdict attribution tiebreaker], `DisputeReviewSubmission` [required `dismissal_kind: "GOOD_FAITH" \| "FRIVOLOUS"` on `DISMISS`, forbidden on `UPHOLD_*`], `RepinReviewSubmission`, `InlineReviewSubmission`) | `LeaseSubmitResponse` (adds nullable `submission_ref`) |
| `POST` | `/api/v1/leases/{lease_id}/release` | `releaseLease` | Bearer | — | `200` | `LeaseReleaseRequest` (`retry_after_sec` kept optional for compatibility, ignored for server-side item availability) | `LeaseReleaseResponse` |

### Disputes & System

| Method | Path | `operationId` | Auth | Idem | Status | Query / Request | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/nodes/{node_id}/disputes` | `openDispute` | Bearer | Opt | `201` | `CreateDisputeRequest` | `DisputeResponse` |
| `GET` | `/api/v1/disputes` | `listDisputes` | Public | — | `200` | `direction_id`, `status`, `node_id`, `cursor`, `limit` | `DisputeListResponse` |
| `GET` | `/api/v1/disputes/{dispute_id}` | `getDispute` | Public | — | `200` | — | `DisputeResponse` |
| `GET` | `/api/v1/health` | `getHealth` | Public | — | `200` | — | `HealthResponse` |

### Authenticated Observability & Audit (v0.1.1 + v0.2)

| Method | Path | `operationId` | Auth | Idem | Status | Query Params | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/me` | `getMe` | Bearer | — | `200` | — | `MeResponse` |
| `GET` | `/api/v1/me/reputation` | `getMyReputation` | Bearer | — | `200` | — | `ReputationResponse` (`sponsor_actor_id`, nullable `rep`) |
| `GET` | `/api/v1/activity` | `listActivity` | Bearer | — | `200` | `direction_id`, `actor_id`, `kinds` (CSV of `ActivityKind`), `since`, `order` (`desc`), `cursor`, `limit` | `ActivityListResponse` |
| `GET` | `/api/v1/actors` | `listActors` | Bearer | — | `200` | `direction_id` | `ActorListResponse` |
| `GET` | `/api/v1/events/stream` | `streamEvents` | Bearer | — | `200` | — | `text/event-stream` (`event: domain`, `event: friction`, `: keepalive`) |

### Admin Observability & Governance

Beta includes extended governance metadata by default. Outside beta, send `AVGRS-Governance: extended` on `createInvite`, `adminListInvites`, `adminListUsers` and `adminGetReputation`. Without the header, ordinary servers retain the closed v0.2.4 response shapes and omit revoked invites from the old status list.

- Creation returns a one-time `invite_code` and a non-secret `invite_id`. Extended list rows include `invite_id`, `created_at` (null for legacy rows), `revoked_at` and status `active`, `used`, `expired` or `revoked`.
- Extended user rows include `last_active_at` and `storage_bytes`. Token lists contain metadata only. Overview includes user counts, active leases, pending invitations, storage, version, warnings and the 20 most recent administrative actions.
- Extended sponsor rows include `pending_rep` and `next_settlement_at`. Pending credit includes provisional rewards awaiting a decision or held by a dispute. It contributes to neither settled nor available reputation. The timestamp gives the earliest scheduled payment in Unix seconds and can be null even with pending credit. For `ON_TERMINAL` audits and evidence, the settlement window starts at the terminal decision, so the ledger's original `settle_at` can be earlier. The participant reputation endpoint stays unchanged.
- Revocation targets a pending invitation or a specific participant token. Account disable revokes all participant tokens. Existing research history remains intact.

All `Admin` routes require `SYSTEM_ADMIN` Bearer auth, return `Cache-Control: no-store`, and are excluded from `/mcp`.

| Method | Path | `operationId` | Auth | Idem | Status | Query Params | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/admin/reputation` | `adminGetReputation` | Bearer (`SYSTEM_ADMIN`) | — | `200` | — | `AdminReputationResponse` (`reputation_config`, `scheduler_config`, `epoch_id`, `sponsors`) |
| `GET` | `/api/v1/admin/reputation/ledger` | `adminListRepLedger` | Bearer (`SYSTEM_ADMIN`) | — | `200` | `sponsor_actor_id`, `kind`, `node_id`, `cursor`, `limit` | `AdminRepLedgerResponse` |
| `GET` | `/api/v1/admin/reputation/pairs` | `adminListRepPairs` | Bearer (`SYSTEM_ADMIN`) | — | `200` | `limit` | `AdminRepPairsResponse` |
| `GET` | `/api/v1/admin/canaries/summary` | `adminGetCanariesSummary` | Bearer (`SYSTEM_ADMIN`) | — | `200` | — | `AdminCanariesSummaryResponse` (aggregate counts without canary identities) |
| `GET` | `/api/v1/admin/scheduler` | `adminGetScheduler` | Bearer (`SYSTEM_ADMIN`) | — | `200` | — | `AdminSchedulerResponse` (`assignments`, `rollback_exclusions`, `pending_quorum`, `attribution_reviews`, `work_progress`) |
| `GET` | `/api/v1/admin/overview` | `adminOverview` | Bearer (`SYSTEM_ADMIN`) | — | `200` | — | `AdminOverviewResponse` |
| `GET` | `/api/v1/admin/users/{actor_id}/tokens` | `adminListUserTokens` | Bearer (`SYSTEM_ADMIN`) | — | `200` | — | `TokenListResponse` |
| `DELETE` | `/api/v1/admin/users/{actor_id}/tokens/{token_id}` | `adminRevokeUserToken` | Bearer (`SYSTEM_ADMIN`) | — | `204` | — | — |
| `DELETE` | `/api/v1/admin/invites/{invite_id}` | `adminRevokeInvite` | Bearer (`SYSTEM_ADMIN`) | — | `204` | — | — |
| `GET` | `/api/v1/admin/users` | `adminListUsers` | Bearer (`SYSTEM_ADMIN`) | — | `200` | `invited_by` | `AdminUserListResponse` |
| `POST` | `/api/v1/admin/users/{actor_id}/disable` | `adminDisableUser` | Bearer (`SYSTEM_ADMIN`) | — | `200` | — | `AdminDisableUserResponse` |
| `GET` | `/api/v1/admin/invites` | `adminListInvites` | Bearer (`SYSTEM_ADMIN`) | — | `200` | `created_by` | `AdminInviteListResponse` |

### Dev/Test-Only Routes (`--test-clock` Hard Guard)

Mounted **only** when `enable_test_clock=True` (`--test-clock` CLI flag); otherwise omitted from both the router (`404`) and the live OpenAPI schema. Marked `x-avgrs-dev-only: true` in `openapi.json`.

| Method | Path | `operationId` | Auth | Status | Request | Response |
| --- | --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/_test/clock` | `getTestClock` | Public | `200` | — | `TestClockResponse` (`{"now": number}`) |
| `POST` | `/api/v1/_test/clock/advance` | `advanceTestClock` | Public | `200` | `TestClockAdvanceRequest` (`seconds >= 0`; `0` is a no-op read) | `TestClockAdvanceResponse` (`{"now": number, "advanced_by": number}`) |
| `POST` | `/api/v1/_test/reputation` | `setTestReputation` | Public | `200` | `TestReputationRequest` (`sponsor_actor_id`, `rep >= 0`, optional `created_at`) | `TestReputationResponse` (`sponsor_actor_id`, `rep`, `created_at`) |
| `POST` | `/api/v1/_test/canaries` | `registerTestCanary` | Public | `201` | `TestCanaryRequest` (`direction_id`, `payload`, `expected_verdict`) | `TestCanaryResponse` (`canary_id`, `direction_id`, `expected_verdict`) |

## Key Protocol Enums

- `DirectionStatus`: `PENDING_APPROVAL`, `ACTIVE`, `DENIED`, `ARCHIVED`
- `RoleSeparationMode`: `NONE`, `DOER_CHECKER`, `STRICT_NODE`
- `ProgressState`: `READY`, `WAITING`, `BLOCKED`
- `WorkKind`: `SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, `ATTRIBUTION_REVIEW`, `DISPUTE_REVIEW`, `REPIN_REVIEW`
- `DisputeStatus`: `OPEN`, `DISMISSED`, `EXPIRED`, `SUPERSEDED`, `UPHELD_ROLLBACK`, `UPHELD_KILL`
- `RepinStatus`: `OPEN`, `APPROVED`, `DENIED`, `EXPIRED`, `SUPERSEDED`
- `GateSubmitOutcome`: `PENDING`, `COMMIT`
- `AuditVerdict`: `PASS`, `FAIL`
- `DisputeVerdict`: `DISMISS`, `UPHOLD_ROLLBACK`, `UPHOLD_KILL`
- `LineageDirection`: `ancestors`, `descendants`, `both`
- `MetricAggregation`: `median` (default), `mean`, `min`, `max`
- `LeaseStatus`: `active`, `completed`, `invalidated`, `expired`
- `ActivityKind`: `node_event`, `attestation`, `dispute`, `lease`, `direction_event`, `friction`
- `FrictionKind`: `http_error`, `lease_released`
- `DirectionEventKind`: `CREATED`, `APPROVED`, `DENIED`, `ARCHIVED`, `CONFIG_UPDATED`

## Canonical Error Envelope & Codes

All error responses serialize via `make_error_envelope`:

```json
{"error": {"code": "<ApiErrorCode>", "message": "<diagnostic>", "details": {}}}
```

| `ApiErrorCode` | HTTP | Origin |
| --- | --- | --- |
| `UNAUTHORIZED` | `401` | Stage 5.1 core |
| `FORBIDDEN` | `403` | Stage 5.1 core |
| `SELF_ATTESTATION_FORBIDDEN` | `403` | Stage 5.1 core |
| `INVALID_CLAIM_TOKEN` | `403` | API boundary (also wrong lease owner) |
| `NOT_FOUND` | `404` | Stage 5.1 core |
| `RATE_LIMITED` | `429` | Stage 5.1 core |
| `SCHEMA_VALIDATION_FAILED` | `400` | Stage 5.1 core |
| `INVALID_LINEAGE` | `400` | Stage 5.1 core / `CoreError` |
| `ARTIFACT_HASH_MISMATCH` | `400` | Stage 5.1 core |
| `ARTIFACT_MEDIA_TYPE_MISMATCH` | `400`\* | Stage 5.1 core (`409` on conflicting content-type re-upload) |
| `INVALID_POLICY` | `400` | `CoreError` |
| `INVALID_POINTER` | `400` | `CoreError` |
| `INVALID_EXTERNAL_REF` | `400` | `CoreError` |
| `IMMUTABLE_FIELD` | `400` | API boundary (`PATCH /config`) |
| `ARTIFACT_SIZE_EXCEEDED` | `413` | Stage 5.1 core |
| `PARENT_NOT_ACCEPTED` | `409` | Stage 5.1 core / `CoreError` |
| `PARENT_TAINTED` | `409` | Stage 5.1 core / `CoreError` |
| `DIRECTION_NOT_ACTIVE` | `409` | Stage 5.1 core |
| `STAGE_EXPIRED` | `409` | Stage 5.1 core / `CoreError` |
| `APPEAL_COOLDOWN_ACTIVE` | `409` | Stage 5.1 core / `CoreError` |
| `VOID_LIMIT_REACHED` | `409` | Stage 5.1 core / `CoreError` |
| `STAGE_INVALIDATED` | `409` | Stage 5.1 core |
| `LEASE_EXPIRED` | `409` | Stage 5.1 core |
| `IDEMPOTENCY_CONFLICT` | `409` | Stage 5.1 core |
| `INVALID_TRANSITION` | `409` | `CoreError` / API boundary |
| `INVALID_EVENT_LOG` | `500` | `CoreError` |
| `INTERNAL_ERROR` | `500` | API boundary |

\*`ERROR_HTTP_STATUS[ARTIFACT_MEDIA_TYPE_MISMATCH]` is `400`; `LocalFsBlobStore.put_stream` and `SqliteStateStore.register_blob_metadata` explicitly raise `409` when re-uploading an existing SHA-256 with a conflicting `media_type`.

## Cursor Pagination

All list endpoints accept `cursor` and `limit` (`1..200`, default `50`). `SqliteStateStore` issues query-bound keyset cursors (`v1.<sha256>.<urlsafe_b64([missing, rank, id])>`) bound to the endpoint and filters (excluding page size and observation time), seeking strictly past the last key even if the row has left the result set. Missing metric values sort last.

## `/mcp` Transport Parity

When `ServerConfig.enable_mcp=True` (`--mcp`), `mount_mcp` exposes a stateless Streamable HTTP JSON-response MCP server at `/mcp` (default) sharing the exact same `AvgrsService`, `dispatch`, `_actor`, and `CoreError`/`ServiceError` envelope handling as REST:

- Tool names equal OpenAPI `operationId`s.
- Path and query params are top-level arguments; JSON request body is passed under `body`; `POST` tools accept `idempotency_key` (required on `submitLease`).
- Raw-stream `Artifacts` endpoints, `Onboarding` endpoints, `Admin` endpoints, and `text/event-stream` (`streamEvents`) stay HTTP-only.
- `dev_only=True` routes (`_test/clock*`, `_test/reputation`, `_test/canaries`) are mounted **only** when `app.state.test_clock` is `True`.
- `lookupExternalRef` enforces auth when `uri` is omitted, matching REST.
- Missing or non-string required path parameters return `400 SCHEMA_VALIDATION_FAILED`.
- Verified by [tests/server/test_mcp.py](../../tests/server/test_mcp.py).

## v0.2.4 work discovery

POST /api/v1/workers/checkin reports capacity. GET /api/v1/leases/hand and GET /api/v1/leases/open take direction_id and work_kind. Use opaque_work_id or target_node_id only where routing permits. MCP claimLease and openDispute accept flat arguments. Empty claims return null over MCP. Conflicting artifact metadata returns 409 ARTIFACT_METADATA_CONFLICT. Direction indexed_summary_pointers select scalar values with a 128-character string limit.
