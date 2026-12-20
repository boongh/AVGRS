# AVGRS Server & Service Layer — M2-I Implementation Contract

This document defines the exact implementation boundary for Milestone **M2-I**
against the locked **M2-T** HTTP black-box conformance suite (`tests/conformance/`)
and frozen wire protocol (`src/avgrs/protocol/`).

## Start the reference server

From the repository root, install the server extra and launch a local conformance instance.

```sh
uv sync --extra server
state_dir=$(mktemp -d)
.venv/bin/python -m avgrs.server --port 8000 \
    --db-path "$state_dir/state.sqlite" --blob-root "$state_dir/blobs" \
    --conformance-tokens --test-clock --mcp \
    --cors-origins http://localhost:5173
```

Pass `--cors-origins` (comma-separated or repeatable) to enable browser CORS for
the standalone thin web client (`web/`). It permits `Authorization`,
`Content-Type`, `Idempotency-Key`, and `X-Expected-Sha256`, and exposes `ETag`
and `Content-Length`.

Reuse the same paths on restart to preserve events, artifacts and logical time.
Each concurrent suite needs a separate port and state directory. Omitting
`--test-clock` removes both clock routes and their MCP tools. The CLI restricts
test mode, fixture credentials and `--allow-unauthenticated-dev` to loopback.

By default, mutations require a bearer token. Set `AVGRS_ADMIN_TOKEN`,
`AVGRS_PROPOSER_TOKEN` and the other actor-specific environment variables
listed in [the conformance guide](../../../tests/conformance/README.md) to
distinct private values for the roles you want to enable. The public test
credentials are accepted only with `--conformance-tokens`. New Directions
require admin approval unless `--auto-approve` is supplied.

The REST API lives under `/api/v1`. The optional `--mcp` flag enables
Streamable HTTP at `/mcp`. Each JSON tool uses its OpenAPI operation ID,
takes path and query parameters as named arguments, and accepts the JSON
request under `body`. Supply `idempotency_key` on submissions. Authenticate
using the same HTTP Authorization header as REST. Upload and download
artifact bytes through REST, then pass their immutable references to tools.
Run `.venv/bin/pytest tests/server/` to check REST and MCP parity.

## Architecture & Module Boundaries

```text
src/avgrs/
├── core/        # Pure, zero-I/O state machine, projection, lineage, metrics, ExternalRef
├── protocol/    # Frozen /api/v1/* error codes, JSON schemas, and OpenAPI 3.1 spec
├── service/     # Transport-agnostic business logic, adapters, auth, and 4 Gates
│   ├── adapters.py   # Clock, StateStore (+ transactional IdempotencyStore), BlobStore,
│   │                 # RateLimiter, LeaseScheduler, EventSink protocols + M2-I stubs
│   ├── auth.py       # Gate 0 ingress AuthPolicy (Actor, AuthAction, BearerTokenAuthPolicy)
│   ├── gates.py      # Pure 3-way (PENDING | COMMIT | DENY) Semantic/Evidence/Acceptance/Dispute
│   └── handlers.py   # Transport-agnostic AvgrsService covering all Stage 5.2 endpoints
└── server/      # Thin transport wiring (FastAPI REST + MCP over AvgrsService)
    └── app.py        # create_app(..., enable_test_clock=False) & mount_mcp(...)
```

**Core dependency direction:** `server -> service -> {protocol, core}`.
`core/` must remain 100% pure (zero I/O, zero wall-clock). `tests/conformance/` must
remain 100% HTTP-only black-box (zero imports from `src/avgrs`).

## Non-Negotiable M2-I Invariants

1. **Canonical Wire Alignment (`src/avgrs/protocol/`):**
   - Every endpoint path, status code, query parameter, JSON field, and
     `{"error": {"code", "message", "details"}}` envelope must match
     `src/avgrs/protocol/errors.py`, `schemas.py`, and `openapi.json` 100%.
2. **`REVIEWER_LEASE`-Only Acceptance Gate (No `AUTO_RULE`):**
   - `AcceptanceGate` only accepts submissions from an `ACCEPTANCE_REVIEW` lease
     (`AcceptancePolicyMode.REVIEWER_LEASE`). There is **no** server-side `AUTO_RULE`.
   - Enforce anti-self-attestation (`acceptance_actor_id != evidence_actor_id` ->
     `403 SELF_ATTESTATION_FORBIDDEN`) unless the Direction explicitly sets
     `allow_self_attestation=True`.
3. **Pure 3-Way Black-Box Gates (`PENDING | COMMIT | DENY`), `attempt_epoch`, & Metric Aggregation (Items 16–17):**
   - Gates never write to SQL directly. `EvidenceGate` supports `required_evidence_count = k >= 1`
     distinct actors via `stage_attestations` (`PENDING` until `k` arrive, then `COMMIT`).
   - **Item 16 (`attempt_epoch`):** Committed `PENDING` evidence attestations are preserved
     during temporary ancestor taint quarantine (active work leases invalidated, new
     claims/submissions blocked during quarantine, `stage_deadline` keeps ticking) and
     resumed upon ancestor `Redo` before expiry (original contributors remain excluded from
     reclaiming the same attempt). Own-stage rollback increments `attempt_epoch`,
     invalidating old partial attestations.
   - **Item 17 (`aggregate_indexed_metrics`):** Supports `MetricAggregation` (`median`
     [default], `mean`, `min`, `max`) over present non-null numeric observations only
     (omit missing/null, never substitute `0`, leave unindexed if all missing/null,
     even-count `median` = arithmetic mean of two middle values, enforcing M1 numeric/
     finite/non-bool pointer rules).
   - Candidate execution failures submit empirical evidence to `EVIDENCED` (evaluated by
     `AcceptanceGate`), whereas host/runner infrastructure failures use `POST /leases/{id}/release`.
4. **Transactional `2xx`-Only Idempotency Precedence Inside `StateStore` (Item 18, Clarification 2):**
   - All mutating `POST` endpoints honor `Idempotency-Key` scoped per
     `(actor_id, endpoint, key)` inside the **same SQL write transaction** as the mutation.
   - Caller authentication and actor-scoped `IdempotencyStore` lookup run **before**
     lifecycle, lease, stage, cooldown, or taint checks.
   - Cache **only committed `2xx` responses** (never `4xx`/`5xx`). Identical retries
     replay the exact original status and response body with zero re-applied side effects
     (even after lease expiry, advancement, rollback, or taint); differing request
     fingerprints return `409 IDEMPOTENCY_CONFLICT`.
5. **Derived `EXPIRED`, Derived Transitive `TAINTED`, & Transitive Lease Invalidation (Item 15, Clarification 1):**
   - Never append a `NODE_EXPIRED` event. Evaluate `effective_stage`, `tainted`,
     `disputes` summary, and lease expiry (`lease_until > now`) deterministically
     using `Clock.now()` and `avgrs.core.projection.project(...)`.
   - **Item 15:** Ancestor rollback permanently invalidates all active **stage-advancing**
     work leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on transitively
     `TAINTED` descendants while leaving `DISPUTE_REVIEW` leases on descendants intact.
     Ancestor `Redo` restores fresh-claim eligibility without resurrecting invalidated
     leases (`409 STAGE_INVALIDATED` on `RENEW` / `SUBMIT`).
6. **Historical Replay vs. Lowered `max_voids_per_node` (Item 19, Clarification 3):**
   - Historical replay passes `max(current_policy.max_voids_per_node, historical_void_count)`
     to `avgrs.core.projection.project(...)` (keeping locked M1-T/M1-I `src/avgrs/core/`
     untouched), while new `TX_VOIDED` commits and `POST /nodes/{id}/disputes` enforce
     strict `current_policy.max_voids_per_node` (`409 VOID_LIMIT_REACHED`).
   - Lowering `max_voids_per_node` below a node's `total_voids` transitions **all** `OPEN`
     disputes on affected nodes (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL`
     uniformly) to `SUPERSEDED` and permanently invalidates their active `DISPUTE_REVIEW`
     leases (`409 STAGE_INVALIDATED`). Raising the cap later never reopens `SUPERSEDED`
     disputes; ordinary forward progress remains permitted.
7. **Raw Streaming `BlobStore`:**
   - `POST /api/v1/artifacts` streams raw bytes, computes authoritative SHA-256 while
     streaming (enforcing `X-Expected-Sha256` -> `400 ARTIFACT_HASH_MISMATCH` and size
     cap -> `413 ARTIFACT_SIZE_EXCEEDED`), and deduplicates atomically.
   - `GET /api/v1/artifacts/{sha256}` streams raw bytes with `Content-Type`,
     `Content-Length`, `ETag: "<sha256>"`, and `Cache-Control: immutable`.
8. **Persistent Deterministic `--test-clock` Hard Production Guard (Item 20, Clarification 4):**
   - Both `GET /api/v1/_test/clock` (`{"now": <float>}`) and
     `POST /api/v1/_test/clock/advance` (`seconds >= 0`, where `0` is a valid no-op read
     returning `{"now": <float>, "advanced_by": 0.0}`) are **not mounted** (`404`) unless
     `enable_test_clock=True` (`--test-clock`) is explicitly passed to `create_app`.
   - `TestClock` persists its logical timestamp alongside the test DB so server restarts
     against the same persistent state neither rewind nor advance simulated time; all
     deadlines retain their absolute logical timestamps.
9. **Shared Service Layer for REST & MCP:**
   - FastAPI routes and `mount_mcp(...)` tools must both delegate to `AvgrsService`
     with zero duplicated domain validation or SQL logic.

## Pluggable v0.1 Adapters (Swap-Ready for Scale)

| Adapter Protocol | v0.1 Implementation (M2-I) | Future Scale Swap |
| --- | --- | --- |
| `StateStore` (+ `IdempotencyStore`) | `SqliteStateStore` (WAL mode + recursive CTEs) | `PostgresStateStore` |
| `BlobStore` | `LocalFsBlobStore` (`<root>/<sha[:2]>/<sha>`) | `S3BlobStore` (S3 / R2 / MinIO) |
| `AuthPolicy` | `BearerTokenAuthPolicy` (open dev or token-gated) | OAuth / GitHub / ORCID / allowlists |
| `RateLimiter` | `InMemoryRateLimiter` (token bucket) | Redis-backed limiter |
| `LeaseScheduler` | `EarliestDeadlineLeaseScheduler` (EDF / FIFO) | Fair-share / urgency scheduler |
| `EventSink` | `BroadcasterEventSink` (+ `FrictionRingBuffer`) | Multi-node Redis / NATS pub-sub broadcaster |

## Verification Gate for M2-I

Before marking M2-I complete, all checks below must pass with zero modifications to
`tests/conformance/`:

```bash
.venv/bin/ruff check src/avgrs/service src/avgrs/server
.venv/bin/pytest tests/core/
AVGRS_BASE_URL=http://127.0.0.1:8000 .venv/bin/pytest tests/conformance/
```
