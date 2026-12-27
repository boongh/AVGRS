# Server & Service Layer

Verified against [src/avgrs/service/](../../src/avgrs/service/), [src/avgrs/server/](../../src/avgrs/server/), and [src/avgrs/server/README.md](../../src/avgrs/server/README.md).

## Layer Overview

- **`avgrs.service`** (`auth.py`, `adapters.py`, `gates.py`, `graph.py`, `handlers.py`, `scheduling.py`, `reputation.py`, `visibility.py`): Transport-agnostic orchestration. `AvgrsService` wraps every mutation in `_write` (fingerprinting, transactional `2xx`-only idempotency lookup/record, secret-minting tombstones, `require_lease_actor` for lease operations, `CoreError -> ServiceError` translation, and non-blocking post-commit `DomainNotification` publishing). Supports optional Direction-specific `deterministic_verifiers` (`DeterministicVerifier` / `DeterministicVerificationContext`), N1 `receipt_consistency_error`, E2 post-verdict `ATTRIBUTION_REVIEW`, N2/E3 work progress instrumentation, and `SYSTEM_ADMIN` observability queries. `read_visibility` / `visible_notification` isolate `canary_items`, private `ACTIVE_STAGES` nodes, unsealing delays, and `OPEN` dispute openers across REST reads and SSE streams.
- **`avgrs.server`** (`__main__.py`, `app.py`, `wire.py`): Thin FastAPI + Starlette ASGI transport wiring all 62 REST routes directly from `ENDPOINT_SPECS` (applying `Cache-Control: no-store` to `Onboarding` and `Admin` responses) and optionally mounting MCP Streamable HTTP (`mount_mcp`, excluding `Artifacts`, `Onboarding`, `Admin`, and SSE, and validating required path parameters as non-empty strings). `wire.dispatch` validates Draft 2020-12 JSON schemas (including `IMMUTABLE_FIELD` and `Idempotency-Key` checks), applies per-reader `Visibility` redaction, and maps records to wire dicts identically for REST and MCP.

## Private beta deployment

The [operator runbook](../../deploy/beta/README.md) starts one Uvicorn worker with `--beta --sqlite-auth`. Beta requires private bootstrap and stable assignment secrets. Free registration, automatic approval, test credentials, the test clock, unauthenticated development, reload and MCP are incompatible with the profile. Interactive API docs are disabled. Health and invite acceptance are public at the application layer. The proxy further limits routes on the agent listener.

[BetaLimits](../../src/avgrs/server/limits.py) provides per-process budgets for requests, transfers and live streams. Tokens for the same participant share actor limits. Streams periodically recheck credentials. [BetaStorage](../../src/avgrs/service/beta_storage.py) accounts for queued bytes and SQLite growth, charges each uploader once per artifact and reconciles interrupted uploads at startup. A full budget returns 507 for new storage writes. Reads, exact committed retries and secret-minting conflict responses remain available. The filesystem cap and reserve are separate from container memory, temporary storage and log limits.

New beta invitations allow ordinary participant roles only. The initial login expires in 30 days. Scoped agent tokens require a nonblank label and expire within 30 days or at the parent deadline, whichever comes first. Only the local bootstrap can mint an unscoped owner PAT. Operator recovery rotates an ordinary participant login with the API stopped. See the [wire contract](wire-protocol.md) for administrative operations.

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
| `--beta` | `False` | Enables strict single-worker deployment, credential and resource limits. |
| `--sqlite-auth` | `False` | Enables SQLite onboarding and exclusive review scheduling. |
| `--enable-free-registration` | `False` | Enables prototype registration on a loopback server. |
| `--cors-origins` | `[]` | Repeatable and/or comma-separated allowed browser CORS origins |

## v0.2 Swarm Server

Set a high-entropy `AVGRS_ADMIN_TOKEN` in the server environment before the first launch to create the SQLite owner. Set `AVGRS_ASSIGNMENT_SECRET` to keep the same draw key across process restarts. The server generates a key at startup when the variable is unset.

```bash
python -m avgrs.server --sqlite-auth --mcp --host 127.0.0.1 --port 8000
```

Serve the built Observatory with an HTTPS reverse proxy that serves `web/dist/` and forwards `/api/` and `/mcp` to the loopback server. Configure the frontend fallback to serve `index.html` for `/join`. Disable proxy buffering for the event stream. Connect as the owner and use **Tokens** to create an invitation link. The join screen provides the token, an MCP configuration, and environment variables.

Set `role_separation_mode` (`NONE`, `DOER_CHECKER`, or `STRICT_NODE`; replaces removed `strict_role_separation`), `proposer_can_evidence`, `required_acceptance_count` (`1` or `2`), `credit_settlement_mode` (`ON_TERMINAL` or `TIMER_WITH_CLAWBACK`), `blind_review_leases`, `rejected_unseal_delay_sec`, `blind_redacted_pointers`, and optionally `deterministic_verifier` when creating a swarm Direction. Use a positive `appeal_cooldown_sec` for re-pin review. Python deployments configure `ServerConfig` fields: `use_sqlite_auth`, `bootstrap_admin_token`, `enable_free_registration`, `reputation_config` (`ReputationConfig`), `scheduler_config` (`AssignmentSchedulerConfig`), and `assignment_secret` (and pass `deterministic_verifiers` to `AvgrsService`). The earliest-deadline scheduler remains the default in static bearer mode.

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
- **`CLAIM_LEASE` role mapping (`_WORKER_ROLES`):** `SEMANTIC_AUDIT -> AUDITOR`, `EVIDENCE_RUN -> EVIDENCER`, `ACCEPTANCE_REVIEW -> REVIEWER`, `ATTRIBUTION_REVIEW -> REVIEWER`, `DISPUTE_REVIEW -> "DISPUTE_ARBITER"`, `REPIN_REVIEW -> "DISPUTE_ARBITER"` (plus `SYSTEM_ADMIN` / Direction admin). In `lease_sponsors`, `SYSTEM_ADMIN` is eligible for `DISPUTE_REVIEW` and `REPIN_REVIEW`.
- **SQLite PAT scoping (`SqliteTokenAuthPolicy`):** Stores salted SHA-256 hashes only in `users`, `api_tokens`, and `invites`. Scoped PATs (`scopes is not None`) strip `SYSTEM_ADMIN`, `DIRECTION_ADMIN`, and `admin_direction_ids`, enforce `action in actor.scopes`, and can only delegate strict subsets (`scopes <= actor.scopes`) when holding `MANAGE_TOKENS` (and inherit the parent token's expiration ceiling). `bootstrap_admin(token=...)` seeds `token_id='bootstrap'` at `max(initial_rep, dispute_min_rep, repin_min_rep)`.
- **Direction-scoped admin claims:** `_authorize_claim_directions` checks concrete `DirectionRecord` context; unscoped claims for Direction admins narrow to their `admin_direction_ids`, while explicit mixed authorized/unauthorized `direction_ids` fail closed with `403 FORBIDDEN`.
- **Untrusted metadata ignored:** `SqliteStateStore.list_admin_direction_ids` returns `()` (ignoring `config.metadata["admin_actor_ids"]`) so `GET /api/v1/me` stays aligned with `AuthPolicy.authorize`.
- **Claim/submit parity (`lease_actor_eligibility_error`):** Single pure predicate shared by `claim_lease_atomic`, `QuorumEvidenceGate`, `ReviewerLeaseAcceptanceGate`, and `_attest`:
  - `EVIDENCE_RUN` excludes actors who already submitted an `EVIDENCE` attestation for the active `(attempt_epoch, pinned_tx_id)` and excludes `created_by` unless `proposer_can_evidence=True` (defaults to `True` for `NONE`, `False` for `DOER_CHECKER`/`STRICT_NODE`).
  - `ACCEPTANCE_REVIEW` excludes actors who contributed any `EVIDENCE` attestation on the current `EVIDENCED` transition unless `allow_self_attestation=True`, and always blocks duplicate votes by the same sponsor in the same `(attempt_epoch, pinned_tx_id)`. Active `ACCEPTANCE_REVIEW` leases are capped at `1` (sequential votes).
  - `role_separation_mode=STRICT_NODE` blocks any sponsor with a prior role on the node, dispute `opened_by`/`target_actors` (including parent `created_by`, approver, and `new_parent_tx_id` attestation signers on `REPIN_REVIEW`), or `created_by` (except `EVIDENCE_RUN` when `proposer_can_evidence=True`). `DOER_CHECKER` separates Doers (`PROPOSAL`, `EVIDENCE_RUN`) from Checkers (`SEMANTIC_AUDIT`, `ACCEPTANCE_REVIEW`, and in v0.2.3 N2 `REPIN_REVIEW` — allowing prior `SEMANTIC`/`ACCEPTANCE` checkers to review re-pins while keeping `DISPUTE_REVIEW` strictly separated).
  - Sponsors in `rollback_exclusions` are excluded from re-contributing on that node until restored via `Redo`.
- **Live authz re-check vs. release:** `renew_lease` and `submit_lease` re-check `AuthPolicy.authorize` with concrete Direction context (after Item 18 idempotency replay and `claim_token` check on submit) so revoked roles cannot extend or finalize held leases. `release_lease` intentionally skips `AuthPolicy.authorize` (requiring only auth, lease ownership, and `claim_token`) so revoked workers can cleanly surrender slots; when `scheduler_config` is enabled, `release_lease` ignores client-supplied `retry_after_sec` in favor of server-side `item_release_delay_sec` (default `0.0s`), applies per-sponsor rate limiting plus escalating `release_cooldown_sec` (`sponsor_release_streaks`, reset on `submit_lease`), and records `item_reclaim_exclusions` for `item_reclaim_cooldown_sec` (bypassed when the releaser is the sole eligible sponsor).

## Pluggable Adapter Implementations

| Protocol | Concrete Implementation | Behavior & Key Details |
| --- | --- | --- |
| `Clock` | `SystemClock` / `TestClock` | `TestClock(state_store=store)` stores time in the `clock` table of the same SQLite DB (sharing transactions; one-time read-only migration from legacy `<db_path>.clock` sidecar). Default initial timestamp `1_700_000_000.0`. |
| `StateStore` (+ `IdempotencyStore` + `SqliteReputation`) | `SqliteStateStore` | WAL mode, `foreign_keys=ON`, `BEGIN IMMEDIATE` write transactions serialized via `RLock`. Core tables: `directions`, `blobs`, `nodes`, `events`, `pins`, `external_refs`, `edges`, `disputes`, `leases`, `availability`, `stage_attestations`, `node_metrics`, `idempotency`, `direction_events`, `clock`. v0.2–v0.2.3 tables: `repin_requests`, `work_assignments`, `canary_items`, `work_progress_metrics`, `sponsor_release_streaks`, `item_reclaim_exclusions`, reputation/attribution/policy tables (`actor_reputation`, `rep_events`, `attribution_reviews`, `actor_pair_stats`, `rollback_exclusions`, `dispute_policy`), and auth tables (`users`, `api_tokens`, `invites`). Recursive CTE over `pins` for transitive lease invalidation. |
| `BlobStore` | `LocalFsBlobStore` | `<blob_root>/<sha256[:2]>/<sha256>` with `.json` metadata sidecar. Streams to temp dir, verifies SHA-256 & `max_bytes`, `fsync`s, publishes atomically via `os.link` (no clobber; `409` on conflicting `media_type`). Shares the service `Clock`. |
| `AuthPolicy` | `BearerTokenAuthPolicy` / `SqliteTokenAuthPolicy` | Static dict lookup or SQLite-backed users/invites/PATs + role/scope/admin checks + optional `RateLimiter`. Open dev mode only when `allow_open_dev=True`. |
| `RateLimiter` | `InMemoryRateLimiter` | Token bucket defaulting to `capacity=120`, `refill_per_sec=2.0`. |
| `LeaseScheduler` | `EarliestDeadlineLeaseScheduler` / `AssignedLeaseScheduler` | Static bearer mode orders by `(stage_deadline or inf, created_at)`. SQLite auth mode uses `AssignedLeaseScheduler` with HMAC-SHA256 priority draw weighted by `min(w_max, sqrt(max(0, available_rep)))` (`rep - locked_rep`), fair-share `select_candidate` (lowest creator backlog first), `AssignmentSchedulerConfig` (`assignment_ttl_sec=60`, `idle_cooldown_sec=120`, `max_release_backoff_sec=3600`, `max_active_proposals_per_sponsor=20`, `item_release_delay_sec=0`, `release_cooldown_sec=30`, `release_cooldown_multiplier=2`, `release_cooldown_window_sec=600`, `max_release_cooldown_sec=600`, `item_reclaim_cooldown_sec=300`), and `ReputationConfig` (`initial_rep=15`, `audit_min_rep=5`, `review_min_rep=min(15, dispute_min_rep)`, `dispute_min_rep=30`, `repin_min_rep=dispute_min_rep`, `w_max=10`, `base_rep_gain=2`, `evidence_rep_gain=base_rep_gain`, `settle_window_sec=3600`, `max_settlement_hold_sec=86400`, `epoch_duration_sec=86400`, `epoch_gain_cap=10`, `min_slash=1`, `semantic_slash_lambda=0.2`, `evidence_slash_lambda=0.2`, `acceptance_slash_lambda=0.35`, `dispute_slash_lambda=acceptance_slash_lambda`, `dispute_min_slash=min_slash`, `repin_slash_lambda=acceptance_slash_lambda`, `repin_min_slash=min_slash`, `bounty_fraction=0.5`, `rollback_slash_cooldown_sec=60`, `dispute_cooldown_sec=60`, `frivolous_cooldown_sec=300`, `dispute_cooldown_multiplier=2`, `max_dispute_cooldown_sec=86400`, `dismissal_threshold=3`, `dismissal_window_sec=86400`, `dismissal_cooldown_sec=600`, `dispute_bond_rep=0`, `frivolous_lambda=0.05`). |
| `EventSink` | `BroadcasterEventSink` / `NoopEventSink` | Thread-safe SSE fan-out (`max_queue_size=256` per subscriber; evicts oldest item when full so slow readers never block commits). Emits `event: domain` and `event: friction`; SSE keepalive defaults to `15.0s` (`ServerConfig.sse_keepalive_sec`). |
| *(telemetry)* | `FrictionRingBuffer` | Bounded in-memory ring buffer (`maxlen=500`). Records HTTP status codes `{400, 403, 409, 413, 429}` (never `401`) and `LEASE_RELEASED` surrenders. Scrubs `Bearer <token>` from `path` and `message`. |

## Security Invariants

- `LeaseSummary` (`GET /api/v1/leases`) permanently omits `claim_token`.
- `FrictionRingBuffer` never records HTTP `401` and never inspects `Authorization` headers; bearer patterns in `path`/`message` are replaced with `Bearer [REDACTED]`.
- `claim_token` validation uses `secrets.compare_digest`.
- `SqliteStateStore.read_visibility` hides `canary_items` from all read endpoints, hides private `ACTIVE_STAGES` / unsealing-delay `REJECTED` nodes from non-admin/non-owner callers (`404 NOT_FOUND` on direct lookup), strips `actor_id`/`attestation_id` from owner in-flight views, redacts `OPEN` dispute `opened_by` from non-admin/non-opener callers, and filters SSE notifications via `AvgrsService.visible_notification`.
- `AvgrsService._write` records post-commit `DomainNotification` inside `try/except` so sink failures never roll back or break committed writes.

## Verification Test Suites

```bash
# Pure core unit & property tests (offline)
.venv/bin/pytest tests/core/

# REST + MCP shared state/auth parity (offline)
.venv/bin/pytest tests/server/

# Claim/submit actor eligibility parity & role revocation (offline)
.venv/bin/pytest tests/service/

# Admin observability, v0.2, v0.2.1, and v0.2.3 contract suites (offline)
.venv/bin/pytest tests/test_observability_api.py tests/v02/ tests/v021/ tests/v023/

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

## v0.2.4 routing

The assigned scheduler defaults to blind checker draws and open evidence selection. SQLite persists worker_checkins, work_offers, work_assignments.slot_idx and acceptance_finality. Hands default to three offers for 300 seconds. Optional check-ins last 90 seconds and shortlists widen every 30 seconds. The Direction cap covers proposal, verified and evidenced stages. Run `.venv/bin/python -m pytest tests/v024/`.
