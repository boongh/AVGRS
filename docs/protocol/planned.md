# Planned / Upcoming Specifications (Unimplemented)

> **Status:** Everything in this document is **planned and NOT yet implemented** in `src/avgrs/`. Do not treat these endpoints, tables, events, or config fields as live protocol behavior. Items move to the main reference docs only after landing in `src/avgrs/`.

Primary sources: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§9–§10) and the locked TDD contract suite in [tests/v02/](../../tests/v02/) ([tests/v02/README.md](../../tests/v02/README.md)).

## v0.2 Planned Extensions (§9.1–§9.3)

### 1. Multi-User Auth & Agent Onboarding (§9.1)

Locked tests: [tests/v02/test_auth_onboarding.py](../../tests/v02/test_auth_onboarding.py).

- **`Actor.sponsor_actor_id: str | None = None`** and `actor.effective_actor_id` (`sponsor_actor_id or actor_id`) so all PATs/agents owned by a user collapse to one root identity for eligibility, reputation, assignment, rate limits, and quotas.
- **`SqliteTokenAuthPolicy`** implementing existing Gate 0 `AuthPolicy` over three tables:
  - `users(actor_id PK, display_name, roles, admin_direction_ids, created_at, disabled_at)`
  - `api_tokens(token_id PK, actor_id FK, token_hash UNIQUE, label, scopes, expires_at, revoked_at, last_used_at, created_at)` — salted SHA-256 hashes only
  - `invites(invite_hash PK, label, roles, existing_actor_id NULL, expires_at, used_at)`
- **Five invite / PAT endpoints:**
  - `POST /api/v1/admin/invites` *(admin)*
  - `POST /api/v1/invites/accept` *(public, rate-limited; returns raw `avgrs_pat_...` once)*
  - `POST /api/v1/me/tokens` *(authenticated; same `actor_id`)*
  - `GET /api/v1/me/tokens` *(authenticated; metadata only)*
  - `DELETE /api/v1/me/tokens/{token_id}` *(authenticated; immediate revocation)*
- **Config-gated prototype free registration:** `POST /api/v1/auth/register`, disabled by default (`ServerConfig.enable_free_registration=False` → `404 NOT_FOUND`). Never grants admin roles, forbids spoofing `sponsor_actor_id`, and seeds `actor_reputation`.

### 2. Gated Structural Re-Pin / Re-Anchor (`PARENT_REPINNED`, §9.2)

Locked tests: [tests/v02/test_core_repin.py](../../tests/v02/test_core_repin.py), [tests/v02/test_repin_service.py](../../tests/v02/test_repin_service.py).

- **5th append-only `NodeEvent`:** `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`, `GateType.REPIN`). Keeps `NODE_CREATED.parents` immutable and folds `ProjectedNode.effective_parents`.
- **Dedicated work kind:** `WorkKind.REPIN_REVIEW` with minimal receipt `{verdict, target_parent_node_id, old_parent_tx_id, new_parent_tx_id, diff_receipt, reason_code?}`.
- **Locked invariants:**
  - `ACCEPTED`-only (`ACCEPTED -> ACCEPTED` same-stage transition, avoiding `stage_deadline`, `attempt_epoch`, and work-lease invalidation).
  - Same `parent_node_id` only; target `parent_tx_id` must be active, `ACCEPTED`, and untainted.
  - Partial re-pinning allowed on `COMBINED` nodes (stays `TAINTED` until all broken pins resolve).
  - Downstream pins remain valid because `_is_active_acceptance` checks `active_tx_ids`.
  - Voiding parent acceptance `b_4` pops `[b_4, repin_tx]`; voiding `repin_tx` reverts `effective_parents` to `a_4` while keeping `B` at `ACCEPTED` (and `TAINTED`). Mirrors invariant A2: forbids `UPHOLD_KILL` targeting `repin_tx`.
  - Separate `ReputationConfig.repin_min_rep` knob defaulting to `dispute_min_rep`. Non-zero `appeal_cooldown_sec` and proportional slashing on overturned re-pins.

### 3. Anti-Collusion Scheduling, Blinding & Prototype Reputation (§9.3)

Locked tests: [tests/v02/test_scheduler_and_reputation.py](../../tests/v02/test_scheduler_and_reputation.py).

- **Parameterized configs:** `ReputationConfig` and `AssignmentSchedulerConfig`.
- **Option 1 exclusive slot assignment:** `AssignedLeaseScheduler.select_candidate(...) -> LeaseCandidate | None` with server-secret HMAC/CSPRNG seed, pre-submission snapshot cutoff (`actor_reputation.created_at`), `assignment_ttl_sec` rotation, idle draw cooldown, and per-`work_kind` queue independence.
- **Blinding (`blind_review_leases=True`):** Masks `node_id` to `opaque_work_id` on `SEMANTIC_AUDIT` / `ACCEPTANCE_REVIEW` lease responses, strips `created_by` and `evidence_attestations[*].actor_id`, bundles review payload inline, returns `404` on `GET /api/v1/nodes/{opaque_work_id}` and `/events`, and makes seeded canaries indistinguishable from real blinded items.
- **Strict role separation (`strict_role_separation`):** Enforces cross-stage `sponsor_actor_id` separation (`auditor != created_by`, `reviewer != created_by / evidence / auditor`, `arbiter != opened_by`, `repin_arbiter != B.created_by / a_7 actors / requester`).
- **Release-backoff cap (`max_release_backoff_sec`):** Caps `retry_after_sec` while preserving v0.1 conformance.
- **Reputation & slashing tables:** `actor_reputation`, `pending_rep_events` (`PENDING | SETTLED | SLASHED`), `work_assignments`, plus optional `actor_pair_stats` and `canary_items`. Concave draw weight `min(w_max, sqrt(rep))`, delayed settlement, pair diminishing returns, epoch gain cap, sharp proportional slash on overturns/canaries (zero on good-faith `DISMISSED`, small on frivolous `DISMISSED`), role-tier gates (`audit_min_rep`, `review_min_rep`, `dispute_min_rep`, `repin_min_rep`), fair-share proposal admission, and scenarios **S1–S5**.

## Post-v0.2 Backlog (§10)

- **§10.1 Production Identity & Governance:** OAuth/OIDC (`identities`), `HttpOnly; Secure; SameSite` browser sessions, OAuth 2.1 / Device Flow for MCP, optional sponsored bot profiles (`POST /api/v1/me/agents`), `direction_admins(direction_id, actor_id, role)`, distributed rate limiting, and auth audit logs.
- **§10.2 Trust Mechanics & Economics:** Quorum floors (`>= 2` reviewers/arbiters), collusion ring detection, appeal ladders/bonds, and public Sybil defenses.
- **§10.3 Infrastructure Scale Swaps:** `PostgresStateStore`, `S3BlobStore` (+ presigned/chunked uploads), Redis `RateLimiter`, fair-share `LeaseScheduler`, multi-node Redis/NATS `EventSink`.
- **§10.4 Milestone M4 (Rust v1.0 & Formal Verification):** Port `core/` to Rust with Kani/Verus proofs and validate against locked `tests/conformance/` (`--features test-clock` compiled out of release builds).
- **§10.5 Open Experiments:** Hybrid Directions, `appeal_cooldown_sec` vs. throughput, `exclude_disputed` heuristics, void-cap calibration, structural parent arity caps, multi-evidencer reconciliation, and SQL recursive CTE scaling at 10k+ nodes.

## Running the Locked v0.2 Contract Suite

```bash
# Lint & format (passes now)
.venv/bin/ruff check tests/v02
.venv/bin/ruff format --check tests/v02

# Expected to fail until v0.2 implementation lands (no skip/xfail markers)
.venv/bin/pytest tests/v02/
```
