# Planned & Upcoming Specifications

Primary sources: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§9–§11) and the locked TDD contract suite in [tests/v02/](../../tests/v02/) ([tests/v02/README.md](../../tests/v02/README.md)).

> **Status update (`2026-12-23`):** The v0.2 (§9.1–§9.3) specifications below have been implemented in `src/avgrs/` and promoted into the main reference docs: [architecture.md](architecture.md), [wire-protocol.md](wire-protocol.md), [server-and-service.md](server-and-service.md), and [client-sdk.md](client-sdk.md). Active upcoming work is the **v0.2.1 Hardening Plan (§11)** below and the **Post-v0.2 Backlog (§10)**.

## v0.2.1 Planned Hardening (§11)

Primary spec: [AVGRS-Client-Server-Architecture-Plan.md §11](../../AVGRS-Client-Server-Architecture-Plan.md#11-v021-hardening-plan-post-adversarial-08) (post-`adversarial-08` / Stages 8–10; breaking changes across `0.n` accepted).

- **§11.1 Role Separation, Rollback Escalation & Escape Hatches:** Replace boolean `strict_role_separation` with per-Direction enum `role_separation_mode` (`"NONE"` | `"DOER_CHECKER"` | `"STRICT_NODE"`, explicit enum dispatch only — never numeric inequalities), covering `EVIDENCE_RUN` and `DISPUTE_REVIEW`; keep separate per-Direction `proposer_can_evidence` flag (default `False` under strict `BLIND_RANDOM`); permanently exclude voided/slashed sponsors from re-contributing to the same node (+ short cooldown) and escalate post-rollback re-acceptance (`k >= 2`); keep Stage Isolation (`primary_score: 0` advances and any `ACCEPTED` node remains eligible as a structural parent).
- **§11.2 Reputation Settlement & Attribution:** Per-Direction `credit_settlement_mode` (`ON_TERMINAL` | `TIMER_WITH_CLAWBACK`), earn-time `epoch_gain_cap`, `rep_ledger` extensions (`CREDIT_VOIDED`, `CREDIT_CLAWBACK`, `BOUNTY_*`, `cause_tx_id`), `rejection_scope` + 2-party slash rule + Shadow Quorums, multi-signer/`EVIDENCED`/`NodeRejectedEvent` slashes, `BOUNTY_PENDING` `Redo` clawback, capped settlement holds, and `record_canary_verdict` settlement-before-read fix.
- **§11.3 Dispute Spam Controls & Deterrence:** `1 OPEN` dispute per `(sponsor_actor_id, node_id)` (cross-sponsor deduplication deferred for now), per-sponsor dismissal cooldown, required `dismissal_kind` (`GOOD_FAITH` | `FRIVOLOUS`), consecutive-dismissal backstop, escalating `FRIVOLOUS` slash, conditional `dispute_bond_rep` (exempting `rep=0` whistleblowers and `REJECTED` self-appeals), and frontier challenger metadata.
- **§11.4 Pre-Terminal Blinding, Isolation & MCP Validation:** Hide `ACTIVE_STAGES` across all REST endpoints and SSE when `blind_review_leases=True`, filter `canary_items` from lease/activity/actor lists, redact owner in-flight `actor_id`/`attestation_id`, strip real `tx_ids` on blinded `submit_lease` responses (returning opaque `submission_ref` / HMAC receipt) and unprivileged SSE broadcasts, add optional `rejected_unseal_delay_sec` / `blind_redacted_pointers`, blind `opened_by` on `DISPUTE_REVIEW`, validate MCP path params in `app.py:654` (`SCHEMA_VALIDATION_FAILED` instead of `KeyError`), and randomize opaque harness `case_id` values.
- **§11.5 Recommended Profile Defaults (v0.2.1):** Small swarms (`n ≈ 5`): `ON_TERMINAL`, `required_acceptance_count=1` + confirmation check on faulted `FAIL` (escalating to `k >= 2` post-rollback), `shadow_overlap_rate=0.15–0.20` (`SEMANTIC_AUDIT`), `bounty_fraction=0.5` (with `Redo` clawback) or `0.0`, `role_separation_mode="STRICT_NODE"` (or `"DOER_CHECKER"` when `n = 3–4`). Larger / wet-lab (`n >= 15`): `TIMER_WITH_CLAWBACK` (slow) / `ON_TERMINAL` (fast), `required_acceptance_count=2`, `shadow_overlap_rate=0.10–0.15` (`SEMANTIC_AUDIT` & `ACCEPTANCE_REVIEW`), `bounty_fraction < 1.0` with `BOUNTY_PENDING` + `Redo` clawback, `role_separation_mode="STRICT_NODE"`, `proposer_can_evidence=False` (`True` opt-in for `OPEN_PICK` wet-lab).
- **§11.6 Additional Draft Ideas *(Not Yet Locked — Plan Log)*:** Asymmetric scheduling (`BLIND_RANDOM` / `DEALT_HAND` / `OPEN_PICK` + `claim_lease` target/hand wire API), worker check-in & derived timed shortlist, anti-fishing on `RELEASE`, multi-slot & Shadow Quorum plumbing, optional commit-reveal & mutation clones, cross-sponsor dispute deduplication (deferred), per-sponsor in-flight WIP cap + fast-fail cooldown, `acceptance_finality_delay_sec` cooling-off, `disputable_tx_ids`, `indexed_summary_pointers`, artifact-equivalence re-pin checks, `REJECTED` visibility toggle, `ARTIFACT_MEDIA_TYPE_MISMATCH` `400`/`409` split, and remaining `AvgrsClient` wrappers.

## Graduated to Main Reference Docs (v0.2, §9.1–§9.3)

- **§9.1 Multi-User Auth & Agent Onboarding** (`tests/v02/test_auth_onboarding.py`) — Implemented via `SqliteTokenAuthPolicy`, `Actor.sponsor_actor_id` / `effective_actor_id`, 6 `Onboarding` endpoints, config-gated `POST /api/v1/auth/register`, secret-minting idempotency tombstones, and strict PAT scope attenuation.
- **§9.2 Gated Structural Re-Pin (`PARENT_REPINNED`)** (`tests/v02/test_core_repin.py`, `tests/v02/test_repin_service.py`) — Implemented in `avgrs.core` (`ParentRepinnedEvent`, `GateType.REPIN`, `effective_parents`), `avgrs.service` (`repin_requests`, `REPIN_REVIEW`, `commit_repin_atomic`), and `avgrs.client` (`request_repin`, `list_repins`).
- **§9.3 Anti-Collusion Scheduling, Blinding & Reputation** (`tests/v02/test_scheduler_and_reputation.py`) — Implemented via `AssignedLeaseScheduler`, `ReputationConfig`, `AssignmentSchedulerConfig`, `SqliteReputation` (8-kind append-only `rep_ledger`, `actor_reputation`, `actor_pair_stats`), `canary_items`, `blind_review_leases`, `strict_role_separation`, `frivolous` dispute dismissals, and `GET /api/v1/me/reputation` + `--test-clock`-gated `/_test/reputation` and `/_test/canaries`.

## Post-v0.2 Backlog (§10 — Not Yet Implemented)

- **§10.1 Production Identity & Governance:** OAuth/OIDC (`identities`), `HttpOnly; Secure; SameSite` browser sessions, OAuth 2.1 / Device Flow for MCP, optional sponsored bot profiles (`POST /api/v1/me/agents`), `direction_admins(direction_id, actor_id, role)`, distributed rate limiting, and auth audit logs.
- **§10.2 Trust Mechanics & Economics:** Quorum floors (`>= 2` reviewers/arbiters), collusion ring detection, appeal ladders/bonds, and public Sybil defenses.
- **§10.3 Infrastructure Scale Swaps:** `PostgresStateStore`, `S3BlobStore` (+ presigned/chunked uploads), Redis `RateLimiter`, fair-share `LeaseScheduler`, multi-node Redis/NATS `EventSink`.
- **§10.4 Milestone M4 (Rust v1.0 & Formal Verification):** Port `core/` (including `PARENT_REPINNED`) to Rust with Kani/Verus proofs and validate against locked `tests/conformance/` (`--features test-clock` compiled out of release builds).
- **§10.5 Open Experiments:** Hybrid Directions, `appeal_cooldown_sec` vs. throughput, `exclude_disputed` heuristics, void-cap calibration, structural parent arity caps, multi-evidencer reconciliation, and SQL recursive CTE scaling at 10k+ nodes.

## Running the Locked v0.2 Contract Suite

```bash
.venv/bin/ruff check tests/v02
.venv/bin/ruff format --check tests/v02
.venv/bin/python -m pytest tests/v02/
```
