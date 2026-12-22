# Locked v0.2 Contract Test Suite (`tests/v02/`)

This suite defines the **locked TDD contract** (M3-T style, failing cleanly until implemented — no `skip`/`xfail` markers) for **v0.2 (§9.1–§9.3)** in [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md).

## Locked Design Decisions
- **§9.1 Auth & Onboarding (`test_auth_onboarding.py`):**
  - `Actor.sponsor_actor_id: str | None = None` (`actor.effective_actor_id` resolves `sponsor_actor_id or actor_id`).
  - `SqliteTokenAuthPolicy` over `users`, `api_tokens` (salted SHA-256 hashes only), and `invites`.
  - Five invite/PAT endpoints: `POST /api/v1/admin/invites` (`expires_in_sec` on HTTP; `expires_at` on Python `create_invite()`), `POST /api/v1/invites/accept`, `POST /api/v1/me/tokens`, `GET /api/v1/me/tokens`, `DELETE /api/v1/me/tokens/{token_id}`.
  - Prototype free registration: separate config-gated `POST /api/v1/auth/register` (`ServerConfig.enable_free_registration=False` by default → `404 NOT_FOUND`). Never grants admin roles, forbids spoofing `sponsor_actor_id`, and seeds `actor_reputation`.
  - Secret-minting endpoints (`POST /api/v1/admin/invites`, `POST /api/v1/invites/accept`, `POST /api/v1/auth/register`, `POST /api/v1/me/tokens`) are **excluded from Item 18 idempotency response-body replay** (retries return `409`; no plaintext secrets or `invite_code` in `idempotency`).
  - Strict PAT scope attenuation (no minting broader/unscoped PATs; sibling token management requires explicit scope or unscoped root PAT; admin privileges never silently inherited by narrow PATs).
  - Bootstrapped owner starts at `>= max(dispute_min_rep, repin_min_rep)`.
- **§9.2 Structural Re-Pin (`test_core_repin.py`, `test_repin_service.py`):**
  - `PARENT_REPINNED` lives in `avgrs.core` (and is in scope for M4 Kani/Verus proofs): 5th append-only `NodeEvent` `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`, `GateType.REPIN`), preserving immutable `NODE_CREATED.parents` and folding `ProjectedNode.effective_parents`.
  - Request lifecycle via `POST /api/v1/nodes/{node_id}/repins` and `GET /api/v1/nodes/{node_id}/repins` over `repin_requests` (`CONTRIBUTOR`-accessible, rate-limited, dedup `409` on identical `OPEN` tuple, derived `EXPIRED`, `DENIED` on `FAIL`, staleness re-check on submit returning `409 STAGE_INVALIDATED` + `SUPERSEDED` if `B` or `a_7` shifted mid-review).
  - Dedicated `WorkKind.REPIN_REVIEW` with minimal receipt (`{verdict, target_parent_node_id, old_parent_tx_id, new_parent_tx_id, diff_receipt, reason_code?}`).
  - Separate `ReputationConfig.repin_min_rep` knob defaulting to `dispute_min_rep`, independently overridable.
  - `ACCEPTED`-only, immutable `parent_node_id`, Rule 1 partial re-pinning on `COMBINED` nodes, downstream pin validity via `active_tx_ids`, Undo/Redo (`b_4` pops `[b_4, repin_tx]`), mirror A2 forbidding `UPHOLD_KILL` targeting `repin_tx`, non-zero `appeal_cooldown_sec`, and proportional slashing (restorable on counter-appeal `Redo`).
- **§9.3 Anti-Collusion Scheduling, Blinding & Reputation (`test_scheduler_and_reputation.py`):**
  - Parameterized `ReputationConfig` and `AssignmentSchedulerConfig` (invariants asserted against config fields, not hardcoded magic constants); tumbling epochs `floor(now / epoch_duration_sec)` reset lazily on write.
  - Option 1 exclusive slot assignment (`AssignedLeaseScheduler.select_candidate(...) -> LeaseCandidate | None`), server-secret HMAC/CSPRNG seed, pre-submission snapshot cutoff (`actor_reputation.created_at`), `assignment_ttl_sec` rotation, idle draw cooldown, and per-`work_kind` queue independence.
  - Once claimed, `lease.lease_until` dominates `work_assignments.expires_at` (renewing extends `work_assignments.expires_at`, capped at `stage_deadline`); late submit returns `409 LEASE_EXPIRED` / `STAGE_INVALIDATED`.
  - Exhausted eligibility pool **fails closed (`204`, wait)** — never silently relaxes `strict_role_separation` or grants a silent admin override.
  - Blinding (`blind_review_leases=True`): `node_id` is masked to `opaque_work_id` on both `SEMANTIC_AUDIT` and `ACCEPTANCE_REVIEW` lease responses, `created_by` and `evidence_attestations[*].actor_id` are stripped, review payload is bundled inline, `GET /api/v1/nodes/{opaque_work_id}` and `/events` return `404`, and seeded canaries return identical blinded response keys/shape over HTTP.
  - `strict_role_separation` enforces cross-stage `sponsor_actor_id` separation (`auditor != created_by`, `reviewer != created_by/evidence/auditor`, `arbiter != opened_by`, `repin_arbiter != B.created_by / a_7 actors / requester`).
  - Release-backoff cap (`max_release_backoff_sec`) preserves v0.1 conformance (`evidencer-2` still sees `204` during capped backoff).
  - Option B append-only `rep_ledger` (`CREDIT_PENDING`, `CREDIT_SETTLED`, `SLASH`, `RESTORE`, `CANARY_CREDIT`, `CANARY_SLASH`, `FRIVOLOUS_DISPUTE_SLASH`) + materialized `actor_reputation` cache updated in the same SQL write transaction. Lazy flush of matured `CREDIT_PENDING` on write paths that read rep (holding settlement while an `OPEN` dispute targets that `tx_id`; pure reads stay lock-free). `SLASH` records `actual_slashed` (post-`0.0` floor) so counter-appeal `Redo` appends `RESTORE` without minting rep; at most one active `SLASH` per `(attestation_id, tx_id)`.
  - Concave capped draw weight `min(w_max, sqrt(rep))`, pair diminishing returns, epoch gain cap, `frivolous: bool = False` on `DISMISS` (`False` → `0` slash, `True` → `FRIVOLOUS_DISPUTE_SLASH`), role-tier gates (`audit_min_rep`, `review_min_rep`, `dispute_min_rep`, `repin_min_rep`), cold-start bootstrap (swarm `initial_rep` in review tier; public hub `rep = 0` canary ladder), fair-share proposal admission cap (`429`) + dequeue ordering, `CONTRIBUTOR`-only `rep = 0` whistleblowing via `open_dispute`, and scenarios S1–S5.

## Verification Commands
```bash
# Lint & format check (passes now):
.venv/bin/ruff check tests/v02
.venv/bin/ruff format --check tests/v02

# Run locked v0.2 suite (expected to fail until v0.2 implementation lands):
.venv/bin/pytest tests/v02/
```
