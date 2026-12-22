# Locked v0.2 Contract Test Suite (`tests/v02/`)

This suite defines the **locked TDD contract** (M3-T style, failing cleanly until implemented — no `skip`/`xfail` markers) for **v0.2 (§9.1–§9.3)** in [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md).

## Locked Design Decisions
- **§9.1 Auth & Onboarding (`test_auth_onboarding.py`):**
  - `Actor.sponsor_actor_id: str | None = None` (`actor.effective_actor_id` resolves `sponsor_actor_id or actor_id`).
  - `SqliteTokenAuthPolicy` over `users`, `api_tokens` (salted SHA-256 hashes only), and `invites`.
  - Five invite/PAT endpoints: `POST /api/v1/admin/invites`, `POST /api/v1/invites/accept`, `POST /api/v1/me/tokens`, `GET /api/v1/me/tokens`, `DELETE /api/v1/me/tokens/{token_id}`.
  - Prototype free registration: separate config-gated `POST /api/v1/auth/register` (`ServerConfig.enable_free_registration=False` by default → `404 NOT_FOUND`). Never grants admin roles, forbids spoofing `sponsor_actor_id`, and seeds `actor_reputation`.
- **§9.2 Structural Re-Pin (`test_core_repin.py`, `test_repin_service.py`):**
  - 5th append-only `NodeEvent`: `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`, `GateType.REPIN`), preserving immutable `NODE_CREATED.parents` and folding `ProjectedNode.effective_parents`.
  - Dedicated `WorkKind.REPIN_REVIEW` with minimal receipt (`{verdict, target_parent_node_id, old_parent_tx_id, new_parent_tx_id, diff_receipt, reason_code?}`).
  - Separate `ReputationConfig.repin_min_rep` knob defaulting to `dispute_min_rep`, independently overridable.
  - `ACCEPTED`-only, immutable `parent_node_id`, Rule 1 partial re-pinning on `COMBINED` nodes, downstream pin validity via `active_tx_ids`, Undo/Redo (`b_4` pops `[b_4, repin_tx]`), mirror A2 forbidding `UPHOLD_KILL` targeting `repin_tx`, non-zero `appeal_cooldown_sec`, and proportional slashing on overturned re-pins.
- **§9.3 Anti-Collusion Scheduling, Blinding & Reputation (`test_scheduler_and_reputation.py`):**
  - Parameterized `ReputationConfig` and `AssignmentSchedulerConfig` (invariants asserted against config fields, not hardcoded magic constants).
  - Option 1 exclusive slot assignment (`AssignedLeaseScheduler.select_candidate(...) -> LeaseCandidate | None`), server-secret HMAC/CSPRNG seed, pre-submission snapshot cutoff (`actor_reputation.created_at`), `assignment_ttl_sec` rotation, idle draw cooldown, and per-`work_kind` queue independence.
  - Blinding (`blind_review_leases=True`): `node_id` is masked to `opaque_work_id` on `SEMANTIC_AUDIT` / `ACCEPTANCE_REVIEW` lease responses, `created_by` and `evidence_attestations[*].actor_id` are stripped, review payload is bundled inline, `GET /api/v1/nodes/{opaque_work_id}` and `/events` return `404`, and seeded canaries are indistinguishable from real blinded items.
  - `strict_role_separation` enforces cross-stage `sponsor_actor_id` separation (`auditor != created_by`, `reviewer != created_by/evidence/auditor`, `arbiter != opened_by`, `repin_arbiter != B.created_by / a_7 actors / requester`).
  - Release-backoff cap (`max_release_backoff_sec`) preserves v0.1 conformance (`evidencer-2` still sees `204` during capped backoff).
  - Concave capped draw weight `min(w_max, sqrt(rep))`, delayed settlement (`pending_rep_events`), pair diminishing returns, epoch gain cap, sharp proportional slash on overturns/canaries (zero slash on good-faith `DISMISSED`, small slash on frivolous `DISMISSED`), role-tier gates (`audit_min_rep`, `review_min_rep`, `dispute_min_rep`, `repin_min_rep`), fair-share proposal admission, open `OPEN_DISPUTE`, and scenarios S1–S5.

## Verification Commands
```bash
# Lint & format check (passes now):
.venv/bin/ruff check tests/v02
.venv/bin/ruff format --check tests/v02

# Run locked v0.2 suite (expected to fail until v0.2 implementation lands):
.venv/bin/pytest tests/v02/
```
