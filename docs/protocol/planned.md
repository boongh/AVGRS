# Planned & Upcoming Specifications

Primary sources: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§9–§13) and the locked TDD contract suite in [tests/v02/](../../tests/v02/) ([tests/v02/README.md](../../tests/v02/README.md)).

> **Status update (`2026-12-25`):** Both the v0.2 (§9.1–§9.3) and **v0.2.1 (§11.1–§11.5)** specifications have been implemented in `src/avgrs/` and promoted into the main reference docs: [architecture.md](architecture.md), [wire-protocol.md](wire-protocol.md), [server-and-service.md](server-and-service.md), and [client-sdk.md](client-sdk.md). Remaining unimplemented work consists of the **v0.2.1+ draft ideas (§11.6)**, the **v0.2.2 hardening draft (§12)**, the **v0.2.3 hardening plan (§13)**, and the **Post-v0.2 Backlog (§10)**.

## v0.2.3 Hardening Plan (§13)

The service owns these changes. Core events, projection and replay stay unchanged. New lab campaigns use fresh databases. See the [service regression scenarios](../../AVGRS-Client-Server-Architecture-Plan.md#136-service-regression-scenarios) for expected results.

- **P0 — [N2: Re-pin eligibility and blocked states](../../AVGRS-Client-Server-Architecture-Plan.md#131-n2--re-pin-eligibility--blocked-state-visibility).** Allow prior checkers to review re-pins under `DOER_CHECKER`. Distinguish structural exhaustion from temporary unavailability using actual sponsor eligibility.
- **P0 — E3 instrumentation & [server-side release retry delay](../../AVGRS-Client-Server-Architecture-Plan.md#135-release-anti-fishing--server-side-retry-backoff):** Instrument stage age, eligible pool size, and assignment latency; ignore client-supplied `retry_after_sec` (`item_release_delay_sec = 0s`).
- **P1 — [E1 + N1: Deterministic verification & receipt consistency](../../AVGRS-Client-Server-Architecture-Plan.md#132-e1--n1--deterministic-verification--receipt-consistency):** Reject contradictory review receipts (e.g. `match: false` + `PASS`) and support optional Direction-specific deterministic checks.
- **P1 — [Derived reputation](../../AVGRS-Client-Server-Architecture-Plan.md#133-derived-reputation-event-log-rep_events).** Fold `rep_events` in `(created_at, commit_seq)` order. Freeze liabilities and cap usage at commit. Fund bounties from actual target slashes and permanently retire each bounty when its overturn is undone.
- **P1 — [E2: Audit credit after rejection](../../AVGRS-Client-Server-Architecture-Plan.md#134-e2--audit-credit-after-rejection).** Require explicit `rejection_scope` on `FAIL`. Commit verdicts at quorum and resolve attribution separately per contribution within three total votes. Neutral removes even settled credit without a slash. A single review cannot impose a punitive slash.
- **P2 — [Release anti-fishing cooldowns](../../AVGRS-Client-Server-Architecture-Plan.md#135-release-anti-fishing--server-side-retry-backoff) & N3:** Calibrate per-sponsor release cooldowns (with small-swarm-safe re-draw exclusion) against E3 telemetry, and revisit canary coverage. E4 and E5 remain unscheduled.

## v0.2.2 Hardening Plan (Draft — §12)

- **Canary generation:** Explore how research Directions can generate blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved. Generation methods and validation criteria remain open.

## v0.2.1+ Additional Draft Ideas *(Not Yet Locked — §11.6)*

Primary log: [AVGRS-Client-Server-Architecture-Plan.md §11.6](../../AVGRS-Client-Server-Architecture-Plan.md#116-additional-v021-draft-ideas-not-yet-locked--plan-log).

- **Shadow Quorums & multi-slot scheduling:** `shadow_overlap_rate` on `SEMANTIC_AUDIT` (and optionally `ACCEPTANCE_REVIEW`), multi-slot plumbing (`slot_idx`, hidden `shadow_extra`), tiebreaker fallback when `pool_size < 4`, optional commit-reveal (`sha256(evidence_payload || salt)`) for multi-evidencer runs, and optional mechanical mutation clones.
- **Asymmetric per-`(Direction, work_kind)` scheduling & `OPEN_PICK` blinding exception:** `BLIND_RANDOM` / `DEALT_HAND` / `OPEN_PICK` policies, `dealt_hand_size`, anonymized `VERIFIED` visibility for `EVIDENCER` actors, server-persisted dealt hands, and `target_node_id`/`opaque_work_id` wire gap on `POST /api/v1/leases/claim`.
- **Liveness-safe assignment, worker check-in & anti-fishing:** `POST /api/v1/workers/checkin`, derived timed shortlist `[primary, backup_1, backup_2]` keyed to stage entry, and stopping `work_assignments` deletion on `RELEASE`.
- **Cross-sponsor dispute deduplication *(deferred)*:** Coalescing concurrent challengers onto one active `DISPUTE_REVIEW` lease per `(node_id, target_tx_id)` if `1 OPEN` per `(sponsor_actor_id, node_id)` + bonds proves insufficient.
- **Per-sponsor active in-flight WIP cap & fast-fail lottery-farming guard:** `max_in_flight_per_sponsor` (optional rep-scaled cap / separate `PROPOSAL` vs. `VERIFIED` caps) plus rolling submission rate limit or post-`REJECTED` cooldown.
- **Pre-frontier cooling-off & `disputable_tx_ids` affordance:** Prospective `acceptance_finality_delay_sec` and `NodeDetailResponse.disputable_tx_ids` reusing the `open_dispute_atomic` probe.
- **Graph discoverability, re-pin artifact checks, visibility toggle & cleanup:** `indexed_summary_pointers`, artifact-equivalence checks on `PARENT_REPINNED`, `REJECTED` unsealing visibility toggle, disambiguating `ARTIFACT_MEDIA_TYPE_MISMATCH` (`400` vs. dedicated `409`), and remaining `AvgrsClient` wrappers (`get_me`, `get_my_reputation`, `list_leases`, `list_activity`, `list_actors`, `checkin_worker`, authenticated `GET /external-refs` directory mode, `OPEN_PICK`/`DEALT_HAND` helpers).

## Graduated to Main Reference Docs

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

## Running the v0.2 Regression Suite

```bash
.venv/bin/ruff check tests/v02
.venv/bin/ruff format --check tests/v02
.venv/bin/python -m pytest tests/v02/
```

`tests/v02/` was aligned with the v0.2.1 Section 11 rules (`role_separation_mode`, `TIMER_WITH_CLAWBACK`/`ON_TERMINAL`, `dismissal_kind`, `available_rep`, and `rep_ledger` replay parity). See [tests/v02/README.md](../../tests/v02/README.md).
