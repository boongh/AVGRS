<!-- last-reviewed-commit: 4d905eaf727db73763ee33d1826d31d9b78177a5e03f6b2699466bac8bf35ae2 -->

# Protocol, Server & Client Changelog

Reverse-chronological log of changes across the scoped core paths (`src/avgrs/{core,protocol,service,server,client}/` and `tests/{core,conformance,server,service,client,v02,v021,v023,v024}/`). Spec, architecture-plan, and swarm-lab deltas are tracked separately under [Spec, Plan & Lab Deltas](#spec-plan--lab-deltas).

## Implemented Core, Protocol, Server & Client

### v0.2.5 · 2026-12-27 · local beta

- `c71a9e9` and `5154386` add audited user, token and invitation management. `e649e3b` adds offline participant recovery. `48a8e84` keeps the older non-beta response shapes by default.
- `bfef3dc`, `49692f5` and `b11e246` bound requests, streams and storage, recover interrupted uploads and preserve exact retries at the disk reserve.
- `9344303`, `e73ee94` and `da5a499` add optional origin-bound transport headers, SDK governance methods and worker shutdown on denied renewal. `58ab2e0` aligns package and wire versions. The OpenAPI artifact describes 62 operations.
- The [private beta checklist](v0.2.5-beta.md) and [operator runbook](../../deploy/beta/README.md) cover the compiled Observatory, local Compose rehearsal and recovery. The core is unchanged.

### v0.2.4 · 2026-12-27 · `20844da..02541ae`

- `0ecac1a` adds parallel reviews, shadow arbitration, worker routing, delayed finality, scope guidance, summary pointers, MCP friction and disabled-account fixes. All four version identifiers now agree.
- `30ddd56` expands the SDK to 57 of 58 endpoints. `dbbd1b7` and `110ddf9` cover scheduling, privacy, accounting and finality in tests/v024.

### v0.2.3 & Admin Observability Sync — `0e0c25dd04c3` (`2026-12-26`)

Incremental review of commits `d1bd1cda07b6..0e0c25dd04c3`:

- **2026-12-25 — `0e0c25dd04c3`, `e32a0983b8c6`, `fd9d5b9` (`tests/v02`, `tests/v021`, `tests/v023`, `tests/test_observability_api.py`):** Add the §13 hardening contract suite (`tests/v023/`) and reconcile `tests/v02/`, `tests/v021/`, and `tests/test_observability_api.py` with derived `rep_events` and §13 rules.
- **2026-12-25 — `27fc70ab8cd7` (`protocol`, `service`):** Regenerate shipped `openapi.json` for v0.2.3 schemas (55 endpoints; `PROTOCOL_VERSION` / `SCHEMA_VERSION` remain `0.2.1`).
- **2026-12-25 — `c254412038b3` (`protocol`, `service`):** Implement N2 `REPIN_REVIEW` eligibility (moving `REPIN_REVIEW` to the `CHECKER` side under `DOER_CHECKER` while keeping `STRICT_NODE` independence), `ProgressState` (`READY` \| `WAITING` \| `BLOCKED`) + E3 `work_progress_metrics` (`WorkProgressItem` on `AdminSchedulerResponse`), and §13.5 release anti-fishing (server-side `item_release_delay_sec=0.0`, escalating per-sponsor `release_cooldown_sec` via `sponsor_release_streaks`, and small-swarm-safe `item_reclaim_cooldown_sec` via `item_reclaim_exclusions`).
- **2026-12-25 — `225377eb9f4f` (`protocol`, `service`):** Implement N1 `receipt_consistency_error` (rejecting contradictory structured review receipts before commit) and E1 optional Direction-specific `deterministic_verifier` (`DeterministicVerifier` / `DeterministicVerificationContext` on `AvgrsService`).
- **2026-12-25 — `903dd874b8f1` (`protocol`, `service`):** Replace the 14-kind `rep_ledger` with derived `rep_events` folded chronologically in `(created_at, commit_seq)` order (frozen commit-time credits/liabilities, target-only slashing, actual-deduction bounty funding, permanent bounty retirement on overturn undo) and implement E2 independent per-contribution attribution with mandatory `rejection_scope` (incl. `UNDETERMINED`), `WorkKind.ATTRIBUTION_REVIEW` (`AttributionReviewSubmission` / `attribution_reviews`), and Neutral fallback.
- **2026-12-25 — `f68d34a92489`, `c746ba4653a2`, `bfc46255c4c2`, `c67b74b3c8ea` (`protocol`, `service`, `server`, `tests/server`, `tests/test_observability_api.py`):** Add v0.2+ admin observability and global re-pin routes (`GET /api/v1/repins` and 8 `SYSTEM_ADMIN` `/api/v1/admin/*` endpoints with `Cache-Control: no-store` and MCP exclusion), bringing `ENDPOINT_SPECS` from 46 to 55. *(Companion Observatory UI commits `9501c3d`, `c6b736b`, `aa84b8c` landed under `web/`.)*

### v0.2.1 Sync — `d1bd1cda07b6` (`2026-12-25`)

Incremental review of commits `6fd9a7b9de5c..d1bd1cda07b6`:

- **2026-12-25 — `845b8305c3c4` (`tests/conformance`):** Use a fresh evidencer after Item 18 rollback in `test_lifecycle_and_leases.py`.
- **2026-12-25 — `27ee526b00f1` (`client`):** Expose v0.2.1 `DirectionSpec` fields (`role_separation_mode`, `proposer_can_evidence`, `required_acceptance_count`, `credit_settlement_mode`, `rejected_unseal_delay_sec`, `blind_redacted_pointers`), `DisputesSummary` challenger/age fields, `LeaseSubmitResult.submission_ref`, `submit_acceptance_review` fault fields (`rejection_scope`, `fault_attestation_indices`), and `submit_dispute_review` `dismissal_kind`.
- **2026-12-25 — `fb599032ad90` (`protocol`, `server`, `service`):** Bump `PROTOCOL_VERSION` / `SCHEMA_VERSION` to `0.2.1` (breaking: replace `strict_role_separation` with `RoleSeparationMode`, require `dismissal_kind` on `DISMISS` and reject `frivolous`). Add `proposer_can_evidence`, `rollback_exclusions`, `rollback_slash_cooldown_sec`, sequential `k=2` / post-rollback acceptance quorum with scope/index fault intersection, 14-kind `rep_ledger` (`cause_tx_id`, `CREDIT_VOIDED`, `CREDIT_CLAWBACK`, `BOUNTY_*`, `ON_TERMINAL`/`TIMER_WITH_CLAWBACK`, earn-time `epoch_gain_cap`, `evidence_rep_gain`, `max_settlement_hold_sec`, canary settlement-before-read fix), `dispute_policy` (1-open cap, escalating cooldowns, rolling dismissal streak, conditional `dispute_bond_rep`, `frivolous_lambda`), `avgrs.service.visibility` (hiding `canary_items`, `ACTIVE_STAGES`, `rejected_unseal_delay_sec`, owner signer redaction, `OPEN` `opened_by` redaction, `blind_redacted_pointers`, `EvidenceWorkContext`, opaque `submission_ref`, `querySubgraph` re-evaluation, SSE filtering), frontier `distinct_challenger_count` / `oldest_dispute_age_sec`, and MCP path-param validation.
- **2026-12-24 — `4f923c4e405f`, `645db1ac4f16`, `0ce662e28dd2` (`tests/client`, `tests/conformance`, `tests/service`):** Migrate client, dispute, eligibility parity, and v0.2 scheduling/repin/reputation conformance expectations and fixture profiles to v0.2.1 (`tests/conformance/README.md`).

### v0.2.0 Sync — `8642d84978d8` (`2026-12-23`)

Incremental review of commits `282db8f37dd6..8642d84978d8`:

- **2026-12-23 — `d9350bf46545` (`tests/conformance`):** Document optional v0.2 swarm, public-hub canary, and production guard profiles in `tests/conformance/README.md`.
- **2026-12-23 — `e73aa12910c0` (`tests/conformance`):** Port v0.2 Tier 1 and Tier 2 black-box HTTP conformance tests (`_v02.py`, `test_v02_onboarding.py`, `test_v02_repins.py`, `test_v02_reputation.py`, `test_v02_scheduling.py`).
- **2026-12-23 — `8b912b02caac` (`protocol`, `server`, `service`):** Add `GET /api/v1/me/reputation` (`getMyReputation`) and `--test-clock`-gated dev/test hooks `POST /api/v1/_test/reputation` (`setTestReputation`) and `POST /api/v1/_test/canaries` (`registerTestCanary`), bringing `ENDPOINT_SPECS` to 46 endpoints.
- **2026-12-22 — `1c9385a2a4e7` (`client`, `protocol`, `server`, `service`):** Implement v0.2 swarm protocol and onboarding: `SqliteTokenAuthPolicy`, invite/PAT/free-registration routes (`Cache-Control: no-store`, secret-minting idempotency tombstones), `REPIN_REVIEW` (`repin_requests`, `POST`/`GET /nodes/{node_id}/repins`), `AssignedLeaseScheduler`, `SqliteReputation` (8-kind append-only `rep_ledger`, `actor_reputation`, `actor_pair_stats`), `canary_items`, `strict_role_separation`, `blind_review_leases` (`opaque_work_id`, `BlindedNodeResponse`), `frivolous` dispute dismissals, `--sqlite-auth`/`--enable-free-registration`, `AVGRS_ASSIGNMENT_SECRET`, and `AvgrsClient.request_repin`/`list_repins` (plus `DirectionSpec` flags and `WorkItem.repin`).
- **2026-12-22 — `edadb5bde955` (`core`):** Add 5th append-only `NodeEvent` `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`, `GateType.REPIN`), `ProjectedNode.effective_parents`, and effective-pin traversal in `compute_taint`.

### Baseline Sync — `282db8f37dd6` (`2026-12-22`)

Initial baseline documentation build covering all implemented milestones through HEAD `282db8f37dd6d78acdb8203f868ba4bb139a452a68cbcb146a769752a22f5651`:

- **2026-12-21 — `6d6e8af4a3cd` (`server`, `tests/server`):** Replace `ServerConfig.worker_dispute_review` flag with explicit `actor_tokens` override parameter on `create_app(...)`; verify role parity in `tests/server/test_mcp.py`.
- **2026-12-21 — `45ae64401c93` (`server`):** Briefly add `worker_dispute_review` option on `ServerConfig` (superseded by `6d6e8af4a3cd`).
- **2026-12-21 — `7c8a0e89bf27`, `1ef6884a3b54`, `cc6738e99b98` (`service`, `client`, `tests/service`):** Enforce Invariant 6 claim/submit actor eligibility parity via shared `lease_actor_eligibility_error`, re-check live authz on `renew_lease`/`submit_lease` while allowing revoked workers to `release_lease`, add Direction-scoped admin claim narrowing, release acceptance lease on self-attestation conflict in `StarterAcceptanceVerifier`, and add focused parity regression tests.
- **2026-12-20 — `091840593294`, `6b7dfeed6e8c`, `cb7dab477a5e` (`protocol`, `service`, `server`):** Add v0.1.1 observability and audit wire schemas (`GET /me`, `GET /leases`, `GET /activity`, `GET /actors`, `GET /events/stream`, authenticated directory list mode on `GET /external-refs`), `direction_events` SQLite table, `FrictionRingBuffer` (excluding `401`, scrubbing Bearer tokens), `BroadcasterEventSink` SSE fan-out, and `--cors-origins` opt-in CORS middleware.
- **2026-12-20 — `526d35695826` → `8171f389e40a` (`core`, `service`, `server`, `client`, `tests/client`):** Adversarial review fixes & locked regressions (H1–H6, A1–A2, M1–M9): preserve nested appeals and validate replay deadlines; preserve matched parentheses in DOI normalization; share transactional `TestClock` with `LocalFsBlobStore`; validate Direction policies and enforce rollback invariants; switch to query-bound keyset cursors; clamp worker heartbeat renewal within granted lifetime; enforce registered starter review criteria; validate `hidden_benchmark` telemetry identity and release on host/dataset failures.
- **2026-12-20 — `0b9e711c69ba`, `ef79ae9fe48d`, `41ebaab86215`, `bc7dfb5d85af` (`service`, `server`, `tests/server`):** Implement `SqliteStateStore`, `LocalFsBlobStore`, `BearerTokenAuthPolicy`, 4 pure 3-way Gates, `AvgrsService`, FastAPI REST + optional `/mcp` Streamable HTTP transport, startup docs, and REST/MCP parity tests.
- **2026-12-20 — `143ef778bb3b`, `7324b8319b7c`, `3fb954dc951a` (`client`):** Implement pure-stdlib `AvgrsClient`, `LeaseWorker`, sandboxed `StarterEvidenceRunner` + `StarterAcceptanceVerifier`, and HTTP-only `HiddenBenchmarkEvidenceClient`.
- **2026-12-20 — `4903e996b73b` → `b060bd39d3c8` (`protocol`, `service`, `server`, `client`, `tests/conformance`, `tests/client`):** Fold Items 15–20 contracts: transitive stage-lease invalidation, `attempt_epoch` partial attestation preservation, multi-evidencer metric aggregation, `2xx`-only idempotency replay precedence, lowered `max_voids_per_node` supersession/replay rules, and persistent `--test-clock` read + `advance(0)` no-op.
- **2026-12-20 — `407fa5dee11b`, `c2dfcc9283f3`, `241cca6ed6a8`, `2bce148e5e04`, `9fcc147d279b` (`protocol`, `server`, `client`, `tests/conformance`, `tests/client`):** Freeze M2-T REST wire schemas and OpenAPI 3.1 spec, define service/server/client stubs, and add locked HTTP black-box conformance and offline client suites.
- **2026-12-20 — `7f8c698d9931`, `f9a4db142fc2`, `3d3cb04f5a38`, `33c23899f3bb`, `4dc199346816`, `97bcc8971a67` (`core`, `tests/core`):** Define and implement pure M1 core types, JSON Pointer metric extraction, arXiv/DOI/HTTP canonicalization, stack-based lifecycle projection, bounded appeals, and structural lineage/transitive taint validation; add locked M1-T unit & property test suite.

---

## Spec, Plan & Lab Deltas

- **2026-12-27 · `02541ae..4d905ea`**. Harness commits `f4ce892`, `7fb5e27` and `ef423d5` cover routing, fixtures and terminal MCP events. Campaign checkpoints `45f541a`, `d10db32` and `ad903fb` record 800/800 turns, two attribution resolutions, a wrong majority and strict-pool exhaustion. Plan §14.8 records calibration candidates. No service changes.

- `4caa797` records §14 implementation decisions and scripted attribution verification. `02541ae` flags portability gaps. The preceding v0.2.3 lab completed 550 turns with zero false acceptances and no split attribution cases.

Non-core deltas across [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md), [AVGRS-Swarm-Lab-Log.md](../../docs/archive/AVGRS-Swarm-Lab-Log.md), and `scripts/mcp_lab.py` (graduated pre-`v0.2.3` plan edits are reflected in the `Implemented` entries above):

- **2026-12-26 — `20844da` (`docs/archive/AVGRS-Swarm-Lab-Log.md`):** Record the 8-run, 550-turn `v0.2.3` controlled campaign and discovery trial (`0` false acceptances; verified N2 `DOER_CHECKER` re-pin recovery & `STRICT_NODE` `BLOCKED`, E1 `array-math` verifier, E3 `work_progress`, N3 `6/10` canary coverage + live slash, and 5-way dispute overlap; surfaced `/mcp` friction-buffer gap, disabled-user `rep_events` edge cases, N1 `"correct": false` gap, E2 Direction scope-rubric need, and MCP UX friction — tracked in [active-patch.md](active-patch.md) and [planned.md](planned.md)).
- **2026-12-26 — `d9fe2ea`, `ec3504c` (`scripts/mcp_lab.py`, `tests/test_mcp_lab.py`, `experiments/v023-*`):** Update `mcp_lab` for `v0.2.3` `rep_events`/E3 telemetry, discovery mode, and deterministic verifiers, and preserve `v0.2.3` campaign scoring and fixture snapshots.
- **2026-12-26 — `602763a` (`AVGRS-Client-Server-Architecture-Plan.md`, `README.md`):** Mark §11 (`v0.2.1`) and §13 (`v0.2.3`) as implemented and consolidate remaining unimplemented §11.6 post-`v0.2.1` ideas into §14 (`v0.2.4` Hardening & Scheduling Plan Draft).
- **2026-12-25 — `f854f7c1ccd3` (`AVGRS-Client-Server-Architecture-Plan.md`):** Add §12 `v0.2.2` Hardening Plan (Draft) covering canary generation for blinded review tasks with independently verifiable answers *(remains unimplemented; `v0.2.3` shipped ahead of `v0.2.2`)*.
- **2026-12-21 — `2e5925d7bbcd` (`AVGRS-Client-Server-Architecture-Plan.md`):** Consolidate deferred post-v0.2 backlog (§10: OAuth/OIDC, trust economics, Postgres/S3/Redis swaps, Rust M4, open experiments).
