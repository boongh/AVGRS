# Wire Protocol Reference (`/api/v1/*`)

Single source of truth: [src/avgrs/protocol/schemas.py](../../src/avgrs/protocol/schemas.py), [src/avgrs/protocol/errors.py](../../src/avgrs/protocol/errors.py), and [src/avgrs/protocol/openapi.json](../../src/avgrs/protocol/openapi.json).

- **OpenAPI:** `3.1.0` (`jsonSchemaDialect: https://json-schema.org/draft/2020-12/schema`)
- **Versions:** `PROTOCOL_VERSION = "0.2.0"`, `SCHEMA_VERSION = "0.2.0"`
- **Alignment:** `build_openapi_spec() == load_openapi_spec()` holds across all **43** endpoints in `ENDPOINT_SPECS`.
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
| `Cache-Control` | Response | `immutable` on `HEAD`/`GET /artifacts/{sha256}`; `no-cache` on `GET /events/stream`. |

## Endpoint Reference (43 Endpoints)

Auth legend: **Public** (`auth_required=False`), **Bearer** (`auth_required=True`), **Cond.** (public when `uri` query param is present, Bearer when omitted).
Idempotency legend: **Opt** (`supports_idempotency=True`), **Req** (`idempotency_required=True`), `—` (none).

### Onboarding and structural re-pins

Paths in this table are relative to `/api/v1`.

| Method | Path | Auth | Status | Request | Response |
| --- | --- | --- | --- | --- | --- |
| `POST` | `/admin/invites` | System admin | `201` | `CreateInviteRequest` | `InviteResponse` |
| `POST` | `/invites/accept` | Public | `201` | `AcceptInviteRequest` | `OnboardedUserResponse` |
| `POST` | `/auth/register` | Public, config-gated | `201` | `RegisterUserRequest` | `OnboardedUserResponse` |
| `POST` | `/me/tokens` | Bearer | `201` | `MintTokenRequest` | `MintTokenResponse` |
| `GET` | `/me/tokens` | Bearer | `200` | — | `TokenListResponse` |
| `DELETE` | `/me/tokens/{token_id}` | Bearer | `204` | — | — |
| `POST` | `/nodes/{node_id}/repins` | Contributor | `201` | `RepinRequest` | `RepinResponse` |
| `GET` | `/nodes/{node_id}/repins` | Bearer | `200` | — | `RepinListResponse` |

Secret-minting routes send `Cache-Control: no-store`. An optional `Idempotency-Key` records a tombstone atomically with issuance. Reusing the key returns `409 IDEMPOTENCY_CONFLICT`. Accepting an already-consumed invite also returns `409`.

A `REPIN_REVIEW` claim includes the request in `repin`. Submit a `RepinReviewSubmission` with the three request identifiers and a diff receipt. Approval appends `PARENT_REPINNED`. A negative verdict records `DENIED`. A stale lease returns `409 STAGE_INVALIDATED` and the request becomes `SUPERSEDED`. Node responses include `effective_parents` when the active pins differ from the historical `parents`.

Blinded review claims include their review payload inline and use an opaque identifier for `node_id`. Use the returned `lease_id` and `claim_token` for renew, release, and submit.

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
- **Immutable (`IMMUTABLE_DIRECTION_FIELDS`, rejected with `400 IMMUTABLE_FIELD`):** `direction_id`, `title`, `hypothesis_schema`, `verification_rubric`, `execution_profile`, `acceptance_criteria`, `indexed_metrics`, `supersedes_direction_id`, `required_evidence_count`, `max_structural_parents`, `max_void_depth`, `allow_self_attestation`.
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
| `GET` | `/api/v1/directions/{direction_id}/frontier` | `getDirectionFrontier` | Public | — | `200` | `sort_by`, `order`, `exclude_tainted` (`true`), `exclude_disputed` (`false`), `cursor`, `limit` | `FrontierResponse` |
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
| `GET` | `/api/v1/leases` | `listLeases` | Bearer | — | `200` | `direction_id`, `work_kind`, `actor_id`, `status`, `cursor`, `limit` | `LeaseListResponse` (`claim_token` always redacted) |
| `POST` | `/api/v1/leases/claim` | `claimLease` | Bearer | Opt | `200` / `204` | `LeaseClaimRequest` | `LeaseClaimResponse` (or empty `204`) |
| `POST` | `/api/v1/leases/{lease_id}/renew` | `renewLease` | Bearer | — | `200` | `LeaseRenewRequest` | `LeaseRenewResponse` |
| `POST` | `/api/v1/leases/{lease_id}/submit` | `submitLease` | Bearer | **Req** | `200` | `LeaseSubmitRequest` (`oneOf`: `SemanticAuditSubmission`, `EvidenceRunSubmission`, `AcceptanceReviewSubmission`, `DisputeReviewSubmission`) | `LeaseSubmitResponse` |
| `POST` | `/api/v1/leases/{lease_id}/release` | `releaseLease` | Bearer | — | `200` | `LeaseReleaseRequest` | `LeaseReleaseResponse` |

### Disputes & System

| Method | Path | `operationId` | Auth | Idem | Status | Query / Request | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `POST` | `/api/v1/nodes/{node_id}/disputes` | `openDispute` | Bearer | Opt | `201` | `CreateDisputeRequest` | `DisputeResponse` |
| `GET` | `/api/v1/disputes` | `listDisputes` | Public | — | `200` | `direction_id`, `status`, `node_id`, `cursor`, `limit` | `DisputeListResponse` |
| `GET` | `/api/v1/disputes/{dispute_id}` | `getDispute` | Public | — | `200` | — | `DisputeResponse` |
| `GET` | `/api/v1/health` | `getHealth` | Public | — | `200` | — | `HealthResponse` |

### Authenticated Observability & Audit (v0.1.1 Additive)

| Method | Path | `operationId` | Auth | Idem | Status | Query Params | Response |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/me` | `getMe` | Bearer | — | `200` | — | `MeResponse` |
| `GET` | `/api/v1/activity` | `listActivity` | Bearer | — | `200` | `direction_id`, `actor_id`, `kinds` (CSV of `ActivityKind`), `since`, `order` (`desc`), `cursor`, `limit` | `ActivityListResponse` |
| `GET` | `/api/v1/actors` | `listActors` | Bearer | — | `200` | `direction_id` | `ActorListResponse` |
| `GET` | `/api/v1/events/stream` | `streamEvents` | Bearer | — | `200` | — | `text/event-stream` (`event: domain`, `event: friction`, `: keepalive`) |

### Dev/Test-Only Deterministic Test Clock (`--test-clock` Hard Guard)

Mounted **only** when `enable_test_clock=True` (`--test-clock` CLI flag); otherwise omitted from both the router (`404`) and the live OpenAPI schema. Marked `x-avgrs-dev-only: true` in `openapi.json`.

| Method | Path | `operationId` | Auth | Status | Request | Response |
| --- | --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/_test/clock` | `getTestClock` | Public | `200` | — | `TestClockResponse` (`{"now": number}`) |
| `POST` | `/api/v1/_test/clock/advance` | `advanceTestClock` | Public | `200` | `TestClockAdvanceRequest` (`seconds >= 0`; `0` is a no-op read) | `TestClockAdvanceResponse` (`{"now": number, "advanced_by": number}`) |

## Key Protocol Enums

- `DirectionStatus`: `PENDING_APPROVAL`, `ACTIVE`, `DENIED`, `ARCHIVED`
- `WorkKind`: `SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, `DISPUTE_REVIEW`
- `DisputeStatus`: `OPEN`, `DISMISSED`, `EXPIRED`, `SUPERSEDED`, `UPHELD_ROLLBACK`, `UPHELD_KILL`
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
- Raw-stream `Artifacts` endpoints and `text/event-stream` (`streamEvents`) stay HTTP-only.
- `_test/clock` tools are mounted **only** when `app.state.test_clock` is `True`.
- `lookupExternalRef` enforces auth when `uri` is omitted, matching REST.
- Verified by [tests/server/test_mcp.py](../../tests/server/test_mcp.py).
