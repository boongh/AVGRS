# Locked M2-T HTTP Black-Box Conformance Suite (`tests/conformance/`)

This test suite defines the **locked black-box HTTP conformance contract** for
**Milestone M2 (Python prototype M2-I)** and **Milestone M4 (Rust v1.0 server)**
against the frozen `/api/v1/*` protocol (`AVGRS-Client-Server-Architecture-Plan.md`).

## Strict Black-Box Purity Rules
- **ZERO imports from `src/avgrs` anywhere in `tests/conformance/`.**
- Uses only the Python standard library (`http.client`, `urllib.parse`, `json`,
  `hashlib`, `uuid`, `os`, `subprocess`, `time`) and `pytest`.
- Speaks exclusively over HTTP against a live server configured via `AVGRS_BASE_URL`.
- Never inspects SQLite tables, local filesystem blob directories, or Python internals.
- Must run **identically** against the Python M2-I server and the Rust v1.0 server.
- **Do NOT modify** locked conformance tests during M2-I or M4 implementation.

## Coverage Map
- `test_directions.py` — Direction lifecycle (`PENDING_APPROVAL -> ACTIVE -> ARCHIVED`,
  `DENIED`), custom `runner_type`, `supersedes_direction_id`, `REVIEWER_LEASE`-only
  acceptance mode, semantic/execution immutability (`400 IMMUTABLE_FIELD`), prospective
  operational `PATCH /config` verified via `--test-clock`, idempotency.
- `test_artifacts.py` — Raw binary streaming (`POST`/`HEAD`/`GET`), `ETag`,
  `Cache-Control: immutable`, `X-Expected-Sha256` (`400 ARTIFACT_HASH_MISMATCH`),
  deduplication, slot `media_type` (`400 ARTIFACT_MEDIA_TYPE_MISMATCH`) & `max_bytes`
  / global 100 MiB caps (`413 ARTIFACT_SIZE_EXCEEDED`), idempotency.
- `test_lifecycle_and_leases.py` — Full `PROPOSAL -> VERIFIED -> EVIDENCED -> ACCEPTED`,
  rejections, runner infra `RELEASE` (with `retry_after_sec`) vs. candidate failure
  empirical submission, unified leases (`CLAIM`, `RENEW`, `SUBMIT`, `RELEASE`,
  `INVALID_CLAIM_TOKEN`, derived `LEASE_EXPIRED`), transactional `Idempotency-Key`
  replay & `IDEMPOTENCY_CONFLICT` (including Item 18 replay-after-rollback
  precedence and non-caching of `4xx` responses), `max_concurrent_leases` +
  `active_lease_count`, `k > 1` multi-evidencer `PENDING -> COMMIT`,
  anti-self-attestation (`403 SELF_ATTESTATION_FORBIDDEN`) &
  `allow_self_attestation=True`.
- `test_disputes_and_taint.py` — Dispute pool, optimistic progress, surgical undo/redo,
  `appeal_cooldown_sec`, Truncate-on-Forward-Progress seal, void limits, Fraud
  Kill-Switch, `409 STAGE_INVALIDATED` on `RENEW`, derived `EXPIRED`, transitive
  `TAINTED` quarantine/self-heal/permanence, plus Section 6 Items 15 (transitive
  stage-lease invalidation while preserving `DISPUTE_REVIEW` leases), 16 (partial
  `PENDING` evidence preservation across ancestor quarantine vs. `attempt_epoch`
  invalidation on own-stage rollback), and 19 (lowering `max_voids_per_node`
  supersedes all `OPEN` disputes including `UPHOLD_KILL`, invalidates active
  `DISPUTE_REVIEW` leases, preserves history & forward progress).
- `test_graph_and_frontier.py` — `NOVEL`/`EXPLOIT`/`COMBINED` & Direction isolation,
  `frontier`, `graph`, `events`, `lineage`, `subgraph`, `edges`, `external-refs`,
  `REVISES`, cross-direction `PORTED_FROM`, `ACCEPTED`-only `SUPPORTS`/`CONTRADICTS`,
  plus Item 17 multi-evidencer `indexed_metrics` aggregation (`median`/`mean`/`min`/`max`,
  omitting missing/null, unindexed when all missing/null).
- `test_auth_and_errors.py` — `UNAUTHORIZED`, `FORBIDDEN`, `RATE_LIMITED`, canonical
  `{"error": {"code", "message", "details"}}` envelope, cursor pagination, and
  Item 20 `--test-clock` contract (`GET /api/v1/_test/clock`, `advance(0)` no-op,
  `404` production guard on both routes, and optional HTTP-only restart persistence
  via `AVGRS_RESTART_CMD`).
- `test_v02_onboarding.py` *(optional v0.2 Tier 1 profile)* — Invite/PAT lifecycle,
  free-registration prod `404` guard (`POST /api/v1/auth/register`) plus test-hook
  prod `404` guards (`POST /api/v1/_test/reputation`, `POST /api/v1/_test/canaries`),
  enabled signup & anti-spoofing, unkeyed invite reuse `409`, secret-minting
  idempotency tombstones (`409`, including restart persistence via
  `AVGRS_V02_RESTART_CMD`), owner vs. invitee bootstrap reputation, and strict PAT
  scope attenuation.
- `test_v02_repins.py` *(optional v0.2 Tier 1 profile)* — `POST`/`GET`
  `/api/v1/nodes/{node_id}/repins`, dedup & concurrent duplicate `409`, `DENIED` on
  `FAIL`, derived `EXPIRED`, descendant self-healing (`effective_parents` vs.
  immutable `parents`), mirror invariant A2 (`UPHOLD_KILL` `409 INVALID_TRANSITION`
  on `repin_tx`), `UPHOLD_ROLLBACK` slash & cooldown, mid-review invalidation races
  (`409 STAGE_INVALIDATED` + `SUPERSEDED`), and cross-sponsor separation.
- `test_v02_scheduling.py` *(optional v0.2 Tier 1 profile)* — Blinding `404`s on
  `SEMANTIC_AUDIT` and `ACCEPTANCE_REVIEW`, zero nodes / 10 actors (`204` + proposal
  allowed), exclusive slot assignment (`200` vs. `204`), `work_kind` queue
  independence, capped release backoff, read-only non-`CONTRIBUTOR` `rep=0`
  `OPEN_DISPUTE`, sponsor-level `429` proposal admission cap, exhausted-pool
  fail-closed `204`, `lease_until` precedence + renew, `S4` cooldown, and `S5`
  fair-share dequeue ordering.
- `test_v02_reputation.py` *(optional v0.2 Tier 2 profile)* — Uses
  `GET /api/v1/me/reputation` and `--test-clock`-gated `POST /api/v1/_test/reputation`
  / `POST /api/v1/_test/canaries` (without exposing internal SQL tables): snapshot
  cutoffs (`node.created_at`, `dispute.opened_at`, `repin.created_at`), `repin_min_rep`
  & role-tier gates, canary onboarding ladder from `rep=0` + blinded canary
  shape/`404` (`AVGRS_V02_CANARY_BASE_URL`), delayed settlement + pair diminishing
  returns + epoch reset + dispute hold/`DISMISS` release, pending-credit Undo/Redo
  observable behavior, lazy flush on claim/slash, `S1`/`S3` slashing, `RESTORE` floor
  + double-slash net balance behavior, and good-faith vs. frivolous `DISMISS`.

## Environment Configuration

| Environment Variable | Default | Actor Role & Permissions |
| --- | --- | --- |
| `AVGRS_BASE_URL` | `http://127.0.0.1:8000` | Target AVGRS HTTP server base URL |
| `AVGRS_ADMIN_TOKEN` | `avgrs-admin-token` | Admin (approve/deny/archive Directions, `PATCH /config`, `DISPUTE_REVIEW`) |
| `AVGRS_PROPOSER_TOKEN` | `avgrs-proposer-token` | Contributor (register Directions, upload blobs, propose, open disputes) |
| `AVGRS_AUDITOR_TOKEN` | `avgrs-auditor-token` | Worker actor #1 (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, artifacts) |
| `AVGRS_EVIDENCER_TOKEN` | `avgrs-evidencer-1-token` | Worker actor #2 (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, artifacts) |
| `AVGRS_EVIDENCER2_TOKEN` | `avgrs-evidencer-2-token` | Distinct worker actor #3 (`k > 1` replication, concurrency) |
| `AVGRS_EVIDENCER3_TOKEN` | `avgrs-evidencer-3-token` | Distinct worker actor #4 (concurrency cap overflow) |
| `AVGRS_REVIEWER_TOKEN` | `avgrs-reviewer-token` | Distinct worker actor #5 (independent `ACCEPTANCE_REVIEW`) |
| `AVGRS_ARBITER_TOKEN` | *(defaults to `AVGRS_ADMIN_TOKEN`)* | Dispute Arbiter (`DISPUTE_REVIEW`) |
| `AVGRS_DISPUTER_TOKEN` | `avgrs-disputer-token` | Authenticated contributor opening disputes (`POST /nodes/{id}/disputes`) |
| `AVGRS_UNPRIVILEGED_TOKEN` | `avgrs-unprivileged-token` | Authenticated non-admin actor (`403 FORBIDDEN` on admin/arbiter routes; allowed to upload artifacts for `429 RATE_LIMITED`) |
| `AVGRS_INVALID_TOKEN` | `avgrs-invalid-token` | Invalid bearer token (`401 UNAUTHORIZED`) |
| `AVGRS_PROD_BASE_URL` | *(unset; skips guard test)* | Optional production server URL (started **without** `--test-clock` and with `enable_free_registration=False`) to assert `404 NOT_FOUND` on `GET /api/v1/_test/clock`, `POST /api/v1/_test/clock/advance`, `POST /api/v1/_test/reputation`, `POST /api/v1/_test/canaries`, and `POST /api/v1/auth/register` |
| `AVGRS_RESTART_CMD` | *(unset; skips restart test)* | Optional shell command that restarts the target server against the **same** database, blob root, and persisted logical clock for Item 20 restart-persistence testing |
| `AVGRS_RESTART_TIMEOUT_SEC` | `30.0` | Maximum seconds to poll `GET /api/v1/health` after `AVGRS_RESTART_CMD` completes |
| `AVGRS_V02_BASE_URL` | *(unset; skips v0.2 Tier 1/2 suite)* | Optional v0.2 **swarm profile** server URL (see profile config below) |
| `AVGRS_V02_ADMIN_TOKEN` | `avgrs-v02-admin-token` | Bootstrapped `SYSTEM_ADMIN` owner token for `AVGRS_V02_BASE_URL` |
| `AVGRS_V02_RESTART_CMD` | *(unset; skips v0.2 restart test)* | Optional shell command restarting `AVGRS_V02_BASE_URL` against the same DB/blob root/clock to test secret-minting idempotency tombstone persistence |
| `AVGRS_V02_CANARY_BASE_URL` | *(unset; skips `rep=0` canary test)* | Optional v0.2 **public-hub canary profile** server URL (`initial_rep=0.0`) |
| `AVGRS_V02_CANARY_ADMIN_TOKEN` | `avgrs-v02-canary-admin-token` | Bootstrapped `SYSTEM_ADMIN` owner token for `AVGRS_V02_CANARY_BASE_URL` |

### Optional server profiles for the v0.2 regression suite

Each profile requires its corresponding URL. The v0.2.1 tests use the following
swarm settings to isolate tier gates, settlement and dismissal penalties. The
cooldown and dismissal settings are fixture choices where
[§11](../../AVGRS-Client-Server-Architecture-Plan.md) leaves defaults open.

1. **Swarm profile (`AVGRS_V02_BASE_URL`)** uses `use_sqlite_auth=True`,
   `enable_free_registration=True`, `enable_test_clock=True`,
   `auto_approve_directions=True` and `bootstrap_admin_token=AVGRS_V02_ADMIN_TOKEN`.

   ```python
   reputation_config = ReputationConfig(
       initial_rep=15.0, audit_min_rep=5.0, review_min_rep=15.0,
       dispute_min_rep=20.0, repin_min_rep=40.0, base_rep_gain=4.0,
       settle_window_sec=60.0, epoch_duration_sec=300.0, epoch_gain_cap=5.0,
       semantic_slash_lambda=0.15, acceptance_slash_lambda=0.45,
       min_slash=2.0, frivolous_lambda=0.1, rollback_slash_cooldown_sec=30.0,
       bounty_fraction=0.0, dismissal_threshold=3, dispute_bond_rep=0.0,
   )
   scheduler_config = AssignmentSchedulerConfig(
       assignment_ttl_sec=60.0, idle_cooldown_sec=120.0,
       max_release_backoff_sec=30.0, max_active_proposals_per_sponsor=2,
   )
   ```

2. **Public-hub canary profile (`AVGRS_V02_CANARY_BASE_URL`)** uses the same
   server options with `AVGRS_V02_CANARY_ADMIN_TOKEN` and
   `ReputationConfig(initial_rep=0.0, audit_min_rep=5.0, review_min_rep=15.0, dispute_min_rep=30.0)`.
3. **Production guard profile (`AVGRS_PROD_BASE_URL`)** uses `enable_test_clock=False`
   and `enable_free_registration=False` to verify `404 NOT_FOUND` on all
   `/_test/*` routes and `/auth/register`.

### Target Server Requirements
Start the target server (Python M2-I or Rust v1.0 built with `--features test-clock`)
with:
1. `--test-clock` enabled (exposes `GET /api/v1/_test/clock` and
   `POST /api/v1/_test/clock/advance` with `seconds >= 0`, persisting the logical
   timestamp alongside the test DB across restarts).
2. Multi-actor bearer token auth configured with distinct `actor_id`s for the tokens
   above (with `AVGRS_INVALID_TOKEN` rejected as `401 UNAUTHORIZED`):
   - **Worker tokens** (`AVGRS_AUDITOR_TOKEN`, `AVGRS_EVIDENCER_TOKEN`,
     `AVGRS_EVIDENCER2_TOKEN`, `AVGRS_EVIDENCER3_TOKEN`, `AVGRS_REVIEWER_TOKEN`)
     MUST map to distinct `actor_id`s and be authorized to claim/submit worker
     leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) and upload
     artifacts. In particular, `evidencer_client` claims `SEMANTIC_AUDIT` (cross-worker
     reclaim) and `ACCEPTANCE_REVIEW` so `test_lifecycle_and_leases.py` exercises
     `AcceptanceGate` anti-self-attestation (`403 SELF_ATTESTATION_FORBIDDEN` and
     the `allow_self_attestation=True` toggle) rather than failing earlier in
     `AuthPolicy` (`403 FORBIDDEN`).
   - **Admin / Arbiter routes** (`approve`, `deny`, `archive`, `PATCH /config`,
     `DISPUTE_REVIEW`) MUST remain restricted to `AVGRS_ADMIN_TOKEN` /
     `AVGRS_ARBITER_TOKEN`, so `AVGRS_UNPRIVILEGED_TOKEN` (and non-admin worker
     tokens) receive `403 FORBIDDEN` on admin operations while `unprivileged_client`
     can still upload artifacts to exercise `429 RATE_LIMITED`.
3. `auto_approve=False` recommended so `PENDING_APPROVAL -> ACTIVE | DENIED`
   governance transitions are exercised end-to-end.

### Parallel Test Worker Isolation (Item 20)
Because `--test-clock` advances a server-wide logical timestamp and `AVGRS_RESTART_CMD`
restarts the target server process, **never point multiple parallel pytest workers
(e.g., `pytest-xdist` or concurrent CI jobs) at the same server instance, database,
or artifact root**. Each parallel worker MUST have its own isolated:
- Server process bound to a dedicated port (`AVGRS_BASE_URL`),
- Persistent database file (including its persisted `--test-clock` timestamp),
- Artifact `BlobStore` root directory, and
- Restart hook (`AVGRS_RESTART_CMD`, if enabled) targeting only that worker's server.

## Verification Commands
```bash
# Lint & collection check (offline, requires no running server):
.venv/bin/ruff check tests/conformance
.venv/bin/ruff format --check tests/conformance
.venv/bin/pytest --collect-only tests/conformance/

# Execute full black-box conformance suite against a running server:
AVGRS_BASE_URL=http://127.0.0.1:8000 .venv/bin/pytest tests/conformance/

# Include Item 20 restart-persistence & production --test-clock guard checks:
AVGRS_BASE_URL=http://127.0.0.1:8000 \
AVGRS_RESTART_CMD="./scripts/restart_test_server.sh" \
AVGRS_PROD_BASE_URL=http://127.0.0.1:8001 \
  .venv/bin/pytest tests/conformance/
```
