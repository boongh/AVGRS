# v0.2 regression tests under v0.2.1

These tests retain the §9 contracts except where §11 of the [architecture plan](../../AVGRS-Client-Server-Architecture-Plan.md) supersedes them. Run them alongside [the v0.2.1 suite](../v021/). Both suites use ordinary assertions without expected-failure markers.

## Locked Design Decisions
- **§9.1 Auth & Onboarding (`test_auth_onboarding.py`):**
  - `Actor.sponsor_actor_id: str | None = None` (`actor.effective_actor_id` resolves `sponsor_actor_id or actor_id`).
  - `SqliteTokenAuthPolicy` over `users`, `api_tokens` (salted SHA-256 hashes only), and `invites`.
  - Five invite/PAT endpoints: `POST /api/v1/admin/invites` (`expires_in_sec` on HTTP; `expires_at` on Python `create_invite()`), `POST /api/v1/invites/accept`, `POST /api/v1/me/tokens`, `GET /api/v1/me/tokens`, `DELETE /api/v1/me/tokens/{token_id}`.
  - Prototype free registration: separate config-gated `POST /api/v1/auth/register` (`ServerConfig.enable_free_registration=False` by default → `404 NOT_FOUND`). Never grants admin roles, forbids spoofing `sponsor_actor_id`, and seeds `actor_reputation`.
  - Secret-minting endpoints (`POST /api/v1/admin/invites`, `POST /api/v1/invites/accept`, `POST /api/v1/auth/register`, `POST /api/v1/me/tokens`) are **excluded from Item 18 idempotency response-body replay**: each atomically writes a non-secret tombstone row in `idempotency` (never plaintext secrets or `invite_code`), returning `409` on retry even across app restarts against the same SQLite DB; unkeyed reuse of an accepted invite also returns `409`.
  - Strict PAT scope attenuation (no minting broader/unscoped PATs; sibling token management requires explicit scope or unscoped root PAT; admin privileges never silently inherited by narrow PATs).
  - Bootstrapped owner starts at `>= max(dispute_min_rep, repin_min_rep)`; ordinary invitees receive review-tier `initial_rep`.
- **§9.2 Structural Re-Pin (`test_core_repin.py`, `test_repin_service.py`):**
  - `PARENT_REPINNED` lives in `avgrs.core` (and is in scope for M4 Kani/Verus proofs): 5th append-only `NodeEvent` `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`, `GateType.REPIN`), preserving immutable `NODE_CREATED.parents` and folding `ProjectedNode.effective_parents`.
  - Request lifecycle via `POST /api/v1/nodes/{node_id}/repins` and `GET /api/v1/nodes/{node_id}/repins` over `repin_requests` (`CONTRIBUTOR`-accessible, rate-limited, dedup `409` on identical `OPEN` tuple, derived `EXPIRED`, `DENIED` on `FAIL`, staleness re-check on submit returning `409 STAGE_INVALIDATED` + `SUPERSEDED` if `B` or `a_7` shifted mid-review).
  - Dedicated `WorkKind.REPIN_REVIEW` with minimal receipt (`{verdict, target_parent_node_id, old_parent_tx_id, new_parent_tx_id, diff_receipt, reason_code?}`).
  - Separate `ReputationConfig.repin_min_rep` knob defaulting to `dispute_min_rep`, independently overridable.
  - `ACCEPTED`-only, immutable `parent_node_id`, Rule 1 partial re-pinning on `COMBINED` nodes, downstream pin validity via `active_tx_ids`, Undo/Redo (`b_4` pops `[b_4, repin_tx]`), mirror A2 forbidding `UPHOLD_KILL` targeting `repin_tx`, non-zero `appeal_cooldown_sec`, and proportional slashing (restorable on counter-appeal `Redo`).
- **§9.3 Anti-Collusion Scheduling, Blinding & Reputation (`test_scheduler_and_reputation.py`):**
  - Parameterized `ReputationConfig` and `AssignmentSchedulerConfig` (invariants asserted against config fields, not hardcoded magic constants); tumbling epochs `floor(now / epoch_duration_sec)` reset lazily on write.
  - Option 1 exclusive slot assignment (`AssignedLeaseScheduler.select_candidate(...) -> LeaseCandidate | None`), server-secret HMAC/CSPRNG seed, pre-submission snapshot cutoffs (`node.created_at` for `SEMANTIC_AUDIT`/`ACCEPTANCE_REVIEW`, `dispute.opened_at` for `DISPUTE_REVIEW`, `repin.created_at` for `REPIN_REVIEW`, including exhausted-pool `204` starvation for post-cutoff invitees), `assignment_ttl_sec` rotation of unclaimed `ASSIGNED` slots, idle draw cooldown, and per-`work_kind` queue independence.
  - Once claimed, `lease.lease_until` dominates `work_assignments.expires_at` (an unrenewed live `CLAIMED` lease never rotates past `assignment_ttl_sec`, and renewing extends `work_assignments.expires_at`, capped at `stage_deadline`); late submit returns `409 LEASE_EXPIRED` / `STAGE_INVALIDATED`.
  - Exhausted eligibility pool **fails closed (`204`, wait)** — never silently relaxes `role_separation_mode` or grants a silent admin override.
  - Blinding (`blind_review_leases=True`): `node_id` is masked to `opaque_work_id` on both `SEMANTIC_AUDIT` and `ACCEPTANCE_REVIEW` lease responses, `created_by` and `evidence_attestations[*].actor_id` are stripped, review payload is bundled inline, `GET /api/v1/nodes/{opaque_work_id}` and `/events` return `404`, and seeded canaries return identical blinded response keys/shape over HTTP.
  - The regression fixtures request `STRICT_NODE` explicitly. The API default is `NONE`. After rollback, the first fresh acceptance vote stays pending and a second independent vote is required. Re-pin fixtures register replacement sponsors before creating the parent so they satisfy the scheduler cutoff.
  - Release-backoff cap (`max_release_backoff_sec`) preserves v0.1 conformance (`evidencer-2` still sees `204` during capped backoff).
  - Replay of the append-only `rep_ledger` must equal `actor_reputation.rep`. Pending and void-only credit and bounty entries contribute zero. A settled credit is clawed back before calculating the slash. Redo restores the amounts actually taken without settling the original credit twice.
  - Tests that need upstream credits to mature before the node reaches a terminal stage select `TIMER_WITH_CLAWBACK`. Other fixtures use `ON_TERMINAL`. The epoch cap applies when the work is earned.
  - `DISMISS` requires `dismissal_kind`. A `GOOD_FAITH` dismissal costs zero. A `FRIVOLOUS` dismissal applies the configured penalty once, including any burned bond.
  - Concave capped draw weight `min(w_max, sqrt(available_rep))`, pair diminishing returns, epoch gain cap, role-tier gates (`audit_min_rep`, `review_min_rep`, `dispute_min_rep`, `repin_min_rep`), cold-start bootstrap (swarm `initial_rep` in review tier; public hub `rep = 0` canary ladder claimed through `claim_lease`), fair-share proposal admission cap (`429`, keyed on `sponsor_actor_id`) + dequeue ordering, non-`CONTRIBUTOR` read-only `rep = 0` whistleblowing via `OPEN_DISPUTE` (relaxing Gate 0 `AuthPolicy.authorize` in `src/avgrs/service/auth.py:170-171`), and scenarios S1–S5.

## Verification commands

```bash
.venv/bin/ruff check tests/v02 tests/v021
.venv/bin/ruff format --check tests/v02 tests/v021
.venv/bin/python -m pytest tests/v02 tests/v021
```
