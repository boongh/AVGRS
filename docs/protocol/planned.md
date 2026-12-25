# Planned & Upcoming Specifications

Primary sources: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§9–§14) and the contract suites in [tests/v02/](../../tests/v02/), [tests/v021/](../../tests/v021/), and [tests/v023/](../../tests/v023/).

> **Status update (`2026-12-26`):** The **v0.2 (§9.1–§9.3)**, **v0.2.1 (§11.1–§11.5)**, **v0.2+ Admin Observability**, and **v0.2.3 (§13)** specifications have been implemented in `src/avgrs/` and promoted into the main reference docs: [architecture.md](architecture.md), [wire-protocol.md](wire-protocol.md), [server-and-service.md](server-and-service.md), and [client-sdk.md](client-sdk.md). *(Wire/package version constants remain `0.2.1` pending a release bump.)* Remaining unimplemented work consists of the **v0.2.2 hardening draft (§12)**, the **v0.2.4 hardening & scheduling draft (§14)** (consolidating remaining unimplemented §11.6 ideas), **v0.2.3 live-telemetry calibration items**, and the **Post-v0.2 Backlog (§10)**.

## v0.2.2 Hardening Plan (Draft — §12)

> Implemented out of numerical order: v0.2.3 (§13) shipped ahead of §12. Only dev/test canary seeding (`POST /api/v1/_test/canaries`) and aggregate reporting (`GET /api/v1/admin/canaries/summary`) exist today.

- **Canary generation:** Explore how research Directions can generate blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved. Generation methods and validation criteria remain open.

## v0.2.4 Hardening & Scheduling Plan (Draft — §14)

Primary log: [AVGRS-Client-Server-Architecture-Plan.md §14](../../AVGRS-Client-Server-Architecture-Plan.md#14-v024-hardening--scheduling-plan-draft) (consolidating remaining unimplemented items from §11.6; already-implemented `dismissal_kind` and §13.5 release anti-fishing have been removed).

- **Shadow Quorums & multi-slot scheduling:** `shadow_overlap_rate` on `SEMANTIC_AUDIT` (and optionally `ACCEPTANCE_REVIEW`), multi-slot plumbing beyond the existing `work_assignments.slot_idx=0` schema (`hidden shadow_extra`), tiebreaker fallback when `pool_size < 4`, optional commit-reveal (`sha256(evidence_payload || salt)`) for multi-evidencer runs, and optional mechanical mutation clones.
- **Asymmetric per-`(Direction, work_kind)` scheduling & `OPEN_PICK` blinding exception:** `BLIND_RANDOM` / `DEALT_HAND` / `OPEN_PICK` policies, `dealt_hand_size`, anonymized `VERIFIED` visibility for `EVIDENCER` actors, server-persisted dealt hands, and `target_node_id`/`opaque_work_id` wire gap on `POST /api/v1/leases/claim`.
- **Worker check-in & derived timed shortlist:** `POST /api/v1/workers/checkin` heartbeat and derived timed shortlist `[primary, backup_1, backup_2]` keyed to stage entry. *(Release anti-fishing — ignoring client `retry_after_sec`, server-side `item_release_delay_sec`, escalating per-sponsor cooldowns, and `item_reclaim_cooldown_sec` — is already implemented in v0.2.3 §13.5.)*
- **Cross-sponsor dispute deduplication *(deferred)*:** Coalescing concurrent challengers onto one active `DISPUTE_REVIEW` lease per `(node_id, target_tx_id)` if `1 OPEN` per `(sponsor_actor_id, node_id)` + bonds proves insufficient.
- **Per-sponsor active in-flight WIP cap & fast-fail lottery-farming guard:** `max_in_flight_per_sponsor` across all `ACTIVE_STAGES` (extending v0.2's `PROPOSAL`-only `max_active_proposals_per_sponsor = 20`, with optional rep-scaled/split caps) plus rolling submission rate limit or post-`REJECTED` cooldown.
- **Pre-frontier cooling-off & `disputable_tx_ids` affordance:** Prospective `acceptance_finality_delay_sec` and `NodeDetailResponse.disputable_tx_ids` reusing the `open_dispute_atomic` probe.
- **Graph discoverability, re-pin artifact checks, visibility toggle & cleanup:** `indexed_summary_pointers`, artifact-equivalence checks on `PARENT_REPINNED`, `REJECTED` unsealing visibility toggle (beyond existing `rejected_unseal_delay_sec`), disambiguating `ARTIFACT_MEDIA_TYPE_MISMATCH` (`400` vs. dedicated `409`), and remaining `AvgrsClient` wrappers (observability, onboarding, admin, global `/repins`, `_test` hooks, `checkin_worker`, authenticated `GET /external-refs` directory mode, `OPEN_PICK`/`DEALT_HAND` helpers).
- **v0.2.3 live-telemetry calibration carry-overs:** Calibrate P2 release cooldown defaults against live E3 pool telemetry, revisit N3 canary coverage, and re-evaluate unscheduled E4/E5 items after running the `v0.2.3` swarm lab campaign.

## Graduated to Main Reference Docs

### v0.2.3 Hardening (§13)
- **§13.1 N2 — Re-pin eligibility & blocked-state visibility:** Moved `REPIN_REVIEW` onto the `CHECKER` side of `DOER_CHECKER`, preserved `STRICT_NODE` independence, and added `ProgressState` (`READY` \| `WAITING` \| `BLOCKED`) + E3 `work_progress_metrics` exposed on `GET /api/v1/admin/scheduler`.
- **§13.2 E1 & N1 — Deterministic verification & receipt consistency:** Added `receipt_consistency_error` to reject contradictory review receipts and optional Direction-level `deterministic_verifier` (`DeterministicVerifier` / `DeterministicVerificationContext`).
- **§13.3 Derived reputation event log (`rep_events`):** Replaced 14-kind `rep_ledger` with append-only `rep_events` folded chronologically in `(created_at, commit_seq)` order, commit-time frozen credits/liabilities, target-only slashing, actual-deduction bounty funding, and permanent bounty retirement on overturn undo.
- **§13.4 E2 — Audit credit after rejection:** Required explicit `rejection_scope` (adding `UNDETERMINED`) on acceptance `FAIL`, immediate verdict commit at quorum, independent per-contribution attribution, `ATTRIBUTION_REVIEW` post-verdict tiebreaker (capped at 3 votes total), and Neutral fallback (no single-reviewer punitive slash).
- **§13.5 Release anti-fishing & server-side retry backoff:** Ignored client `retry_after_sec` for item-wide availability (`item_release_delay_sec=0s`), added escalating per-sponsor `release_cooldown_sec` (`sponsor_release_streaks`) and small-swarm-safe `item_reclaim_cooldown_sec` (`item_reclaim_exclusions`).

### v0.2+ Admin Observability & Governance
- Added global `GET /api/v1/repins`, 8 `SYSTEM_ADMIN`-only `/api/v1/admin/*` endpoints (`reputation`, `reputation/ledger`, `reputation/pairs`, `canaries/summary`, `scheduler`, `users`, `users/{actor_id}/disable`, `invites`) with `Cache-Control: no-store` and MCP exclusion, plus Observatory economy, repin queue, 2D graph, and governance views in `web/`.

### v0.2.1 Hardening (§11.1–§11.5)
- **§11.1 Role separation & rollback exclusion:** Replaced `strict_role_separation` with `role_separation_mode` (`NONE` \| `DOER_CHECKER` \| `STRICT_NODE`), `proposer_can_evidence`, `rollback_exclusions`, `rollback_slash_cooldown_sec`, and post-rollback `k >= 2` acceptance escalation.
- **§11.2 Reputation settlement, quorum & attribution:** `required_acceptance_count ∈ {1, 2}`, `ON_TERMINAL` / `TIMER_WITH_CLAWBACK`, earn-time `epoch_gain_cap`, `evidence_rep_gain`, 14-kind `rep_ledger` (`cause_tx_id`, `CREDIT_VOIDED`, `CREDIT_CLAWBACK`, `BOUNTY_*`), scope/index intersection, `k=1` void-only faulted `FAIL`, `max_settlement_hold_sec`, and `record_canary_verdict` settlement-before-read fix.
- **§11.3 Dispute spam controls:** `dispute_policy`, `1 OPEN` per `(sponsor, node)`, required `dismissal_kind` (`GOOD_FAITH` \| `FRIVOLOUS`), escalating cooldowns & `FRIVOLOUS` slash (bond included), conditional `dispute_bond_rep`, and frontier `distinct_challenger_count` / `oldest_dispute_age_sec`.
- **§11.4 Pre-terminal blinding, isolation & MCP validation:** `avgrs.service.visibility` hiding `canary_items`, `ACTIVE_STAGES`, and `rejected_unseal_delay_sec` across REST/SSE, `blind_redacted_pointers`, `EvidenceWorkContext`, owner signer redaction, `OPEN` `opened_by` redaction, opaque `submission_ref` (`tx_ids: []`), `querySubgraph` visibility re-evaluation, and MCP path-param validation.
- **§11.5 Profile defaults:** Small-swarm vs. larger/wet-lab defaults documented in [AVGRS-Client-Server-Architecture-Plan.md §11.5](../../AVGRS-Client-Server-Architecture-Plan.md#115-recommended-profile-defaults--minimum-pool-sizes-v021).

### v0.2 Core Extensions (§9.1–§9.3)

- **§9.1 Multi-User Auth & Agent Onboarding** (`tests/v02/test_auth_onboarding.py`) — Implemented via `SqliteTokenAuthPolicy`, `Actor.sponsor_actor_id` / `effective_actor_id`, 6 `Onboarding` endpoints, config-gated `POST /api/v1/auth/register`, secret-minting idempotency tombstones, and strict PAT scope attenuation.
- **§9.2 Gated Structural Re-Pin (`PARENT_REPINNED`)** (`tests/v02/test_core_repin.py`, `tests/v02/test_repin_service.py`) — Implemented in `avgrs.core` (`ParentRepinnedEvent`, `GateType.REPIN`, `effective_parents`), `avgrs.service` (`repin_requests`, `REPIN_REVIEW`, `commit_repin_atomic`), and `avgrs.client` (`request_repin`, `list_repins`).
- **§9.3 Anti-Collusion Scheduling, Blinding & Reputation** (`tests/v02/test_scheduler_and_reputation.py`) — Implemented via `AssignedLeaseScheduler`, `ReputationConfig`, `AssignmentSchedulerConfig`, `SqliteReputation` (8-kind append-only `rep_ledger`, `actor_reputation`, `actor_pair_stats`), `canary_items`, `blind_review_leases`, `strict_role_separation`, `frivolous` dispute dismissals, and `GET /api/v1/me/reputation` + `--test-clock`-gated `/_test/reputation` and `/_test/canaries`.

## Post-v0.2 Backlog (§10 — Not Yet Implemented)

- **§10.1 Production Identity & Governance:** OAuth/OIDC (`identities`), `HttpOnly; Secure; SameSite` browser sessions, OAuth 2.1 / Device Flow for MCP, optional sponsored bot profiles (`POST /api/v1/me/agents`), `direction_admins(direction_id, actor_id, role)`, distributed rate limiting, and auth audit logs.
- **§10.2 Trust Mechanics & Economics:** Quorum floors (`>= 2` reviewers/arbiters), collusion ring detection, appeal ladders/bonds, and public Sybil defenses.
- **§10.3 Infrastructure Scale Swaps:** `PostgresStateStore`, `S3BlobStore` (+ presigned/chunked uploads), Redis `RateLimiter`, fair-share `LeaseScheduler`, multi-node Redis/NATS `EventSink`.
- **§10.4 Milestone M4 (Rust v1.0 & Formal Verification):** Port `core/` (including `PARENT_REPINNED`) to Rust with Kani/Verus proofs and validate against locked `tests/conformance/` (`--features test-clock` compiled out of release builds).
- **§10.5 Open Experiments:** Hybrid Directions, `appeal_cooldown_sec` vs. throughput, `exclude_disputed` heuristics, void-cap calibration, structural parent arity caps, multi-evidencer reconciliation, and SQL recursive CTE scaling at 10k+ nodes.

## Running the v0.2 – v0.2.3 Regression Suites

```bash
.venv/bin/ruff check tests/v02 tests/v021 tests/v023 tests/test_observability_api.py
.venv/bin/ruff format --check tests/v02 tests/v021 tests/v023 tests/test_observability_api.py
.venv/bin/python -m pytest tests/v02/ tests/v021/ tests/v023/ tests/test_observability_api.py
```

`tests/v02/` and `tests/v021/` were reconciled with the v0.2.3 Section 13 rules (`rep_events`, mandatory `rejection_scope`, `ATTRIBUTION_REVIEW`, N2 re-pin eligibility, and release anti-fishing). See [tests/v02/README.md](../../tests/v02/README.md).
