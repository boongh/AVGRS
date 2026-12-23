# Server & Service Layer

Verified against [src/avgrs/service/](../../src/avgrs/service/), [src/avgrs/server/](../../src/avgrs/server/), and [src/avgrs/server/README.md](../../src/avgrs/server/README.md).

## Layer Overview

- **`avgrs.service`** (`auth.py`, `adapters.py`, `gates.py`, `graph.py`, `handlers.py`, `scheduling.py`, `reputation.py`): Transport-agnostic orchestration. `AvgrsService` wraps every mutation in `_write` (fingerprinting, transactional `2xx`-only idempotency lookup/record, secret-minting tombstones, `require_lease_actor` for lease operations, `CoreError -> ServiceError` translation, and non-blocking post-commit `DomainNotification` publishing).
- **`avgrs.server`** (`__main__.py`, `app.py`, `wire.py`): Thin FastAPI + Starlette ASGI transport wiring REST routes directly from `ENDPOINT_SPECS` and optionally mounting MCP Streamable HTTP (`mount_mcp`). `wire.dispatch` validates Draft 2020-12 JSON schemas (including `IMMUTABLE_FIELD` and `Idempotency-Key` checks) and maps records to wire dicts identically for REST and MCP.

## CLI Flags (`python -m avgrs.server`)

| Flag | Default | Purpose |
| --- | --- | --- |
| `--host` | `127.0.0.1` | Bind host. Development, conformance, and free-registration modes require a loopback bind. |
| `--port` | `8000` | Listen port |
| `--db-path` | `avgrs.sqlite3` | SQLite WAL database path |
| `--blob-root` | `avgrs_blobs` | Local content-addressed artifact root (`<root>/<sha[:2]>/<sha>`) |
| `--test-clock` | `False` | Enables persistent `TestClock` and mounts `/api/v1/_test/clock*` (and MCP clock tools) |
| `--mcp` | `False` | Mounts Streamable HTTP MCP endpoint at `/mcp` |
| `--auto-approve` | `False` | Creates new Directions directly in `ACTIVE` instead of `PENDING_APPROVAL` |
| `--allow-unauthenticated-dev` | `False` | Allows missing `Authorization` header to map to `Actor("local-dev", {SYSTEM_ADMIN})` |
| `--conformance-tokens` | `False` | Enables documented local fixture tokens (`avgrs-<actor_id>-token`, excluding `ARBITER` and `RATE_LIMITED`) |
| `--sqlite-auth` | `False` | Enables SQLite onboarding and exclusive review scheduling. |
| `--enable-free-registration` | `False` | Enables prototype registration on a loopback server. |
| `--cors-origins` | `[]` | Repeatable and/or comma-separated allowed browser CORS origins |

## v0.2 Swarm Server

Set a high-entropy `AVGRS_ADMIN_TOKEN` in the server environment before the first launch to create the SQLite owner. Set `AVGRS_ASSIGNMENT_SECRET` to keep the same draw key across process restarts. The server generates a key at startup when the variable is unset.

```bash
python -m avgrs.server --sqlite-auth --mcp --host 127.0.0.1 --port 8000
```

Serve the built Observatory with an HTTPS reverse proxy that serves `web/dist/` and forwards `/api/` and `/mcp` to the loopback server. Configure the frontend fallback to serve `index.html` for `/join`. Disable proxy buffering for the event stream. Connect as the owner and use **Tokens** to create an invitation link. The join screen provides the token, an MCP configuration, and environment variables.

Set `strict_role_separation` and `blind_review_leases` when creating a swarm Direction. Use a positive `appeal_cooldown_sec` for re-pin review. Python deployments configure `ServerConfig` fields: `use_sqlite_auth`, `bootstrap_admin_token`, `enable_free_registration`, `reputation_config` (`ReputationConfig`), `scheduler_config` (`AssignmentSchedulerConfig`), and `assignment_secret`. The earliest-deadline scheduler remains the default in static bearer mode.

## Environment Variables (Static Bearer Tokens)

`_tokens(conformance)` in [app.py](../../src/avgrs/server/app.py) loads distinct actors (every actor also receives `CONTRIBUTOR`):

| Env Var | `actor_id` | Roles (in addition to `CONTRIBUTOR`) | Conformance Default (`--conformance-tokens`) |
| --- | --- | --- | --- |
| `AVGRS_ADMIN_TOKEN` | `admin` | `SYSTEM_ADMIN` | `avgrs-admin-token` |
| `AVGRS_ARBITER_TOKEN` | `arbiter` | `DISPUTE_ARBITER` | *(none; may alias admin token)* |
| `AVGRS_PROPOSER_TOKEN` | `proposer` | *(none)* | `avgrs-proposer-token` |
| `AVGRS_DISPUTER_TOKEN` | `disputer` | *(none)* | `avgrs-disputer-token` |
| `AVGRS_AUDITOR_TOKEN` | `auditor` | `AUDITOR`, `EVIDENCER`, `REVIEWER` | `avgrs-auditor-token` |
| `AVGRS_EVIDENCER_TOKEN` | `evidencer-1` | `AUDITOR`, `EVIDENCER`, `REVIEWER` | `avgrs-evidencer-1-token` |
| `AVGRS_EVIDENCER2_TOKEN` | `evidencer-2` | `AUDITOR`, `EVIDENCER`, `REVIEWER` | `avgrs-evidencer-2-token` |
| `AVGRS_EVIDENCER3_TOKEN` | `evidencer-3` | `AUDITOR`, `EVIDENCER`, `REVIEWER` | `avgrs-evidencer-3-token` |
| `AVGRS_REVIEWER_TOKEN` | `reviewer` | `AUDITOR`, `EVIDENCER`, `REVIEWER` | `avgrs-reviewer-token` |
| `AVGRS_UNPRIVILEGED_TOKEN` | `unprivileged` | *(none)* | `avgrs-unprivileged-token` |
| `AVGRS_RATE_LIMITED_TOKEN` | `rate-limited` | *(none)* | *(none)* |

Distinct actors require distinct tokens (raising `ValueError` on collision, except `ARBITER` aliasing `admin`). Programmatic callers can pass `actor_tokens: Mapping[str, Actor]` to `create_app(...)` to completely replace environment and conformance credentials for the default service.

## CORS Configuration

When `ServerConfig.cors_origins` is non-empty, `CORSMiddleware` allows:
- **Methods:** `GET`, `POST`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`
- **Allowed headers:** `Authorization`, `Content-Type`, `Idempotency-Key`, `X-Expected-Sha256`
- **Exposed headers:** `ETag`, `Content-Length`

## Auth Policy & Claim/Submit Actor Eligibility Parity

- **Gate 0 (`BearerTokenAuthPolicy` / `SqliteTokenAuthPolicy`):** Separate from the 4 lifecycle Gates. Authorizes `AuthAction` (`CREATE_DIRECTION`, `ADMIN_DIRECTION`, `SUBMIT_PROPOSAL`, `UPLOAD_ARTIFACT`, `CLAIM_LEASE`, `OPEN_DISPUTE`, `READ_DIRECTION`, `READ_OBSERVABILITY`, `REQUEST_REPIN`, `MANAGE_TOKENS`, `CREATE_INVITE`) and invokes `RateLimiter` keyed by `f"{actor.effective_actor_id}:{action}"`. `OPEN_DISPUTE`, `READ_DIRECTION`, `READ_OBSERVABILITY`, and `MANAGE_TOKENS` are open to any authenticated caller (including non-`CONTRIBUTOR` read-only actors). `CREATE_INVITE` requires `SYSTEM_ADMIN`.
- **`CLAIM_LEASE` role mapping (`_WORKER_ROLES`):** `SEMANTIC_AUDIT -> AUDITOR`, `EVIDENCE_RUN -> EVIDENCER`, `ACCEPTANCE_REVIEW -> REVIEWER`, `DISPUTE_REVIEW -> "DISPUTE_ARBITER"`, `REPIN_REVIEW -> "DISPUTE_ARBITER"` (plus `SYSTEM_ADMIN` / Direction admin). In `lease_sponsors`, `SYSTEM_ADMIN` is eligible for `DISPUTE_REVIEW` and `REPIN_REVIEW`.
- **SQLite PAT scoping (`SqliteTokenAuthPolicy`):** Stores salted SHA-256 hashes only in `users`, `api_tokens`, and `invites`. Scoped PATs (`scopes is not None`) strip `SYSTEM_ADMIN`, `DIRECTION_ADMIN`, and `admin_direction_ids`, enforce `action in actor.scopes`, and can only delegate strict subsets (`scopes <= actor.scopes`) when holding `MANAGE_TOKENS` (and inherit the parent token's expiration ceiling). `bootstrap_admin(token=...)` seeds `token_id='bootstrap'` at `max(initial_rep, dispute_min_rep, repin_min_rep)`.
- **Direction-scoped admin claims:** `_authorize_claim_directions` checks concrete `DirectionRecord` context; unscoped claims for Direction admins narrow to their `admin_direction_ids`, while explicit mixed authorized/unauthorized `direction_ids` fail closed with `403 FORBIDDEN`.
- **Untrusted metadata ignored:** `SqliteStateStore.list_admin_direction_ids` returns `()` (ignoring `config.metadata["admin_actor_ids"]`) so `GET /api/v1/me` stays aligned with `AuthPolicy.authorize`.
- **Claim/submit parity (`lease_actor_eligibility_error`):** Single pure predicate shared by `claim_lease_atomic`, `QuorumEvidenceGate`, `ReviewerLeaseAcceptanceGate`, and `_attest`:
  - `EVIDENCE_RUN` excludes actors who already submitted an `EVIDENCE` attestation for the active `(attempt_epoch, pinned_tx_id)`.
  - `ACCEPTANCE_REVIEW` excludes actors who contributed any `EVIDENCE` attestation on the current `EVIDENCED` transition unless `allow_self_attestation=True`.
  - When `strict_role_separation=True`, `ACCEPTANCE_REVIEW` additionally excludes prior `SEMANTIC` auditors, and `REPIN_REVIEW` excludes `requested_by`, parent `created_by`, and the approver of `new_parent_tx_id`.
- **Live authz re-check vs. release:** `renew_lease` and `submit_lease` re-check `AuthPolicy.authorize` with concrete Direction context (after Item 18 idempotency replay and `claim_token` check on submit) so revoked roles cannot extend or finalize held leases. `release_lease` intentionally skips `AuthPolicy.authorize` (requiring only auth, lease ownership, and `claim_token`) so revoked workers can cleanly surrender slots; when `scheduler_config` is enabled, `release_lease` applies a per-sponsor `InMemoryRateLimiter` and caps `retry_after_sec` at `max_release_backoff_sec`.

## Pluggable Adapter Implementations

| Protocol | Concrete Implementation | Behavior & Key Details |
| --- | --- | --- |
| `Clock` | `SystemClock` / `TestClock` | `TestClock(state_store=store)` stores time in the `clock` table of the same SQLite DB (sharing transactions; one-time read-only migration from legacy `<db_path>.clock` sidecar). Default initial timestamp `1_700_000_000.0`. |
| `StateStore` (+ `IdempotencyStore` + `SqliteReputation`) | `SqliteStateStore` | WAL mode, `foreign_keys=ON`, `BEGIN IMMEDIATE` write transactions serialized via `RLock`. Core tables: `directions`, `blobs`, `nodes`, `events`, `pins`, `external_refs`, `edges`, `disputes`, `leases`, `availability`, `stage_attestations`, `node_metrics`, `idempotency`, `direction_events`, `clock`. v0.2 tables: `repin_requests`, `work_assignments`, `canary_items`, plus reputation tables (`actor_reputation`, `rep_ledger`, `actor_pair_stats`) and auth tables (`users`, `api_tokens`, `invites`). Recursive CTE over `pins` for transitive lease invalidation. |
| `BlobStore` | `LocalFsBlobStore` | `<blob_root>/<sha256[:2]>/<sha256>` with `.json` metadata sidecar. Streams to temp dir, verifies SHA-256 & `max_bytes`, `fsync`s, publishes atomically via `os.link` (no clobber; `409` on conflicting `media_type`). Shares the service `Clock`. |
| `AuthPolicy` | `BearerTokenAuthPolicy` / `SqliteTokenAuthPolicy` | Static dict lookup or SQLite-backed users/invites/PATs + role/scope/admin checks + optional `RateLimiter`. Open dev mode only when `allow_open_dev=True`. |
| `RateLimiter` | `InMemoryRateLimiter` | Token bucket defaulting to `capacity=120`, `refill_per_sec=2.0`. |
| `LeaseScheduler` | `EarliestDeadlineLeaseScheduler` / `AssignedLeaseScheduler` | Static bearer mode orders by `(stage_deadline or inf, created_at)`. SQLite auth mode uses `AssignedLeaseScheduler` with HMAC-SHA256 priority draw weighted by `min(w_max, sqrt(max(0, rep)))`, fair-share `select_candidate` (lowest creator backlog first), `AssignmentSchedulerConfig` (`assignment_ttl_sec=60`, `idle_cooldown_sec=120`, `max_release_backoff_sec=3600`, `max_active_proposals_per_sponsor=20`), and `ReputationConfig` (`initial_rep=15`, `audit_min_rep=5`, `review_min_rep=min(15, dispute_min_rep)`, `dispute_min_rep=30`, `repin_min_rep=dispute_min_rep`, `w_max=10`, `base_rep_gain=2`, `settle_window_sec=3600`, `epoch_duration_sec=86400`, `epoch_gain_cap=10`, `min_slash=1`, `semantic_slash_lambda=0.2`, `acceptance_slash_lambda=0.35`, `frivolous_dispute_slash=0.05`). |
| `EventSink` | `BroadcasterEventSink` / `NoopEventSink` | Thread-safe SSE fan-out (`max_queue_size=256` per subscriber; evicts oldest item when full so slow readers never block commits). Emits `event: domain` and `event: friction`; SSE keepalive defaults to `15.0s` (`ServerConfig.sse_keepalive_sec`). |
| *(telemetry)* | `FrictionRingBuffer` | Bounded in-memory ring buffer (`maxlen=500`). Records HTTP status codes `{400, 403, 409, 413, 429}` (never `401`) and `LEASE_RELEASED` surrenders. Scrubs `Bearer <token>` from `path` and `message`. |

## Security Invariants

- `LeaseSummary` (`GET /api/v1/leases`) permanently omits `claim_token`.
- `FrictionRingBuffer` never records HTTP `401` and never inspects `Authorization` headers; bearer patterns in `path`/`message` are replaced with `Bearer [REDACTED]`.
- `claim_token` validation uses `secrets.compare_digest`.
- `AvgrsService._write` records post-commit `DomainNotification` inside `try/except` so sink failures never roll back or break committed writes.

## Verification Test Suites

```bash
# Pure core unit & property tests (offline)
.venv/bin/pytest tests/core/

# REST + MCP shared state/auth parity (offline)
.venv/bin/pytest tests/server/

# Claim/submit actor eligibility parity & role revocation (offline)
.venv/bin/pytest tests/service/

# HTTP-only black-box conformance (against running server with --test-clock --conformance-tokens)
AVGRS_BASE_URL=http://127.0.0.1:8000 .venv/bin/pytest tests/conformance/

# Optional Item 20 restart-persistence, production guards & v0.2 Tier 1/2 profiles
AVGRS_BASE_URL=http://127.0.0.1:8000 \
AVGRS_RESTART_CMD="./scripts/restart_test_server.sh" \
AVGRS_PROD_BASE_URL=http://127.0.0.1:8001 \
AVGRS_V02_BASE_URL=http://127.0.0.1:8002 \
AVGRS_V02_ADMIN_TOKEN=avgrs-v02-admin-token \
AVGRS_V02_CANARY_BASE_URL=http://127.0.0.1:8003 \
AVGRS_V02_CANARY_ADMIN_TOKEN=avgrs-v02-canary-admin-token \
  .venv/bin/pytest tests/conformance/
```

The optional v0.2 black-box conformance suites (`test_v02_onboarding.py`, `test_v02_repins.py`, `test_v02_scheduling.py`, `test_v02_reputation.py`) skip gracefully when `AVGRS_V02_BASE_URL` / `AVGRS_V02_CANARY_BASE_URL` are unset. `AVGRS_PROD_BASE_URL` asserts `404 NOT_FOUND` on `/_test/clock`, `/_test/clock/advance`, `/_test/reputation`, `/_test/canaries`, and `/auth/register`. See [tests/conformance/README.md](../../tests/conformance/README.md) for exact swarm/canary profile configs and parallel worker isolation rules.
