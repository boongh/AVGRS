# AVGRS Server & Service Layer — M2-I Implementation Contract

This document defines the exact implementation boundary for Milestone **M2-I**
against the locked **M2-T** HTTP black-box conformance suite (`tests/conformance/`)
and frozen wire protocol (`src/avgrs/protocol/`).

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
3. **Pure 3-Way Black-Box Gates (`PENDING | COMMIT | DENY`):**
   - Gates never write to SQL directly. `EvidenceGate` supports `required_evidence_count = k >= 1`
     distinct actors via `stage_attestations` (`PENDING` until `k` arrive, then `COMMIT`).
   - Candidate execution failures submit empirical evidence to `EVIDENCED` (evaluated by
     `AcceptanceGate`), whereas host/runner infrastructure failures use `POST /leases/{id}/release`.
4. **Transactional Idempotency Inside `StateStore`:**
   - All mutating `POST` endpoints honor `Idempotency-Key` scoped per
     `(actor_id, endpoint, key)` inside the **same SQL write transaction** as the mutation.
   - Identical body replays the stored status/body; differing body returns
     `409 IDEMPOTENCY_CONFLICT`.
5. **Derived `EXPIRED` & Derived Transitive `TAINTED` (Zero Background Reapers):**
   - Never append a `NODE_EXPIRED` event. Evaluate `effective_stage`, `tainted`,
     `disputes` summary, and lease expiry (`lease_until > now`) deterministically
     using `Clock.now()` and `avgrs.core.projection.project(...)`.
6. **Raw Streaming `BlobStore`:**
   - `POST /api/v1/artifacts` streams raw bytes, computes authoritative SHA-256 while
     streaming (enforcing `X-Expected-Sha256` -> `400 ARTIFACT_HASH_MISMATCH` and size
     cap -> `413 ARTIFACT_SIZE_EXCEEDED`), and deduplicates atomically.
   - `GET /api/v1/artifacts/{sha256}` streams raw bytes with `Content-Type`,
     `Content-Length`, `ETag: "<sha256>"`, and `Cache-Control: immutable`.
7. **Deterministic `--test-clock` Hard Production Guard:**
   - `POST /api/v1/_test/clock/advance` is **not mounted** (`404`) unless
     `enable_test_clock=True` (`--test-clock`) is explicitly passed to `create_app`.
8. **Shared Service Layer for REST & MCP:**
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
| `EventSink` | `NoopEventSink` | SSE / WebSocket live UI broadcaster |

## Verification Gate for M2-I

Before marking M2-I complete, all checks below must pass with zero modifications to
`tests/conformance/`:

```bash
.venv/bin/ruff check src/avgrs/service src/avgrs/server
.venv/bin/pytest tests/core/
AVGRS_BASE_URL=http://127.0.0.1:8000 .venv/bin/pytest tests/conformance/
```
