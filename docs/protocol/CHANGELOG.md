<!-- last-reviewed-commit: 6fd9a7b9de5cbfea8bc0d44e95aca9f28da87f764ad6e515f976e9deea6696ad -->

# Protocol, Server & Client Changelog

Reverse-chronological log of changes across the scoped core paths (`src/avgrs/{core,protocol,service,server,client}/` and `tests/{core,conformance,server,service,client}/`). Planned/upcoming specification changes are separated under [Planned / Upcoming](#planned--upcoming).

## Implemented Core, Protocol, Server & Client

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

## Planned / Upcoming

Unimplemented specifications tracked in [planned.md](planned.md) (source paths: `AVGRS-Client-Server-Architecture-Plan.md` and `tests/v02/`):

- **2026-12-24 — `6fd9a7b9de5c` (`AVGRS-Client-Server-Architecture-Plan.md`):** Log unlocked v0.3 draft ideas under §11.6 (`BLIND_RANDOM`/`DEALT_HAND`/`OPEN_PICK` scheduling & `claim_lease` wire gap, worker check-in & derived timed shortlist, anti-fishing on `RELEASE`, 3-sponsor Doer/Checker matrix + multi-slot plumbing, optional commit-reveal & mutation clones, per-sponsor in-flight WIP cap + fast-fail cooldown, `acceptance_finality_delay_sec`, `disputable_tx_ids`, `indexed_summary_pointers`, artifact-equivalence re-pin checks, `REJECTED` visibility toggle, `ARTIFACT_MEDIA_TYPE_MISMATCH` `400`/`409` split, and remaining `AvgrsClient` wrappers).
- **2026-12-24 — `96e239554d31` (`AVGRS-Client-Server-Architecture-Plan.md`):** Add locked v0.3 hardening plan (§11.1–§11.5): `strict_role_separation` covering `DISPUTE_REVIEW` and separate `proposer_can_evidence`, `credit_settlement_mode` (`ON_TERMINAL` | `TIMER_WITH_CLAWBACK`) with earn-time `epoch_gain_cap` and `rep_ledger` void/clawback/bounty extensions, `rejection_scope` + 2-party anti-griefing gate + Shadow Quorums, `record_canary_verdict` settlement-before-read ordering fix, dispute spam/cooldown/bond controls with required `dismissal_kind`, pre-terminal blinding & `ACTIVE_STAGES` isolation, and small-swarm vs. larger/wet-lab profile defaults.
- **2026-12-22 — `053a70c38dda` (`tests/v02`):** Apply review fixes across the locked v0.2 contract suite (`README.md`, `test_auth_onboarding.py`, `test_core_repin.py`, `test_repin_service.py`, `test_scheduler_and_reputation.py`).
- **2026-12-22 — `b96f26f3004d` (`AVGRS-Client-Server-Architecture-Plan.md`):** Lock v0.2 `rep_ledger` (8 kinds, `UNIQUE(kind, ref_event_id)`), pre-submission snapshot cutoffs across all 4 gated queues, pending-credit Undo/Redo, and tombstone rules.
- **2026-12-22 — `dffb086b8f3a` (`tests/v02`):** Align locked v0.2 contract suite with `rep_ledger` and expand onboarding, re-pin, and scheduler/reputation coverage.
- **2026-12-22 — `2eabd73765fc` (`AVGRS-Client-Server-Architecture-Plan.md`):** Adopt `rep_ledger`, core `PARENT_REPINNED`, secret-minting idempotency exemptions, and v0.2 hardening rules (now implemented in `src/avgrs/` as noted above).
- **2026-12-22 — `3d60c65e1d5e` (`tests/v02`):** Add locked v0.2 TDD contract suite (`test_auth_onboarding.py`, `test_core_repin.py`, `test_repin_service.py`, `test_scheduler_and_reputation.py`, `README.md`).
- **2026-12-22 — `f1001cc6915e` (`AVGRS-Client-Server-Architecture-Plan.md`):** Lock v0.2 auth (`sponsor_actor_id`, config-gated `POST /auth/register`), `PARENT_REPINNED` (`ACCEPTED`-only, `REPIN_REVIEW`, `repin_min_rep`), and anti-collusion/blinding/reputation decisions.
- **2026-12-21 — `2e5925d7bbcd` (`AVGRS-Client-Server-Architecture-Plan.md`):** Add v0.2 invite-link/PAT auth plan (§9.1) and consolidate deferred post-v0.2 backlog (§10).
- **2026-12-21 — `f1b8a473db02` (`AVGRS-Client-Server-Architecture-Plan.md`):** Add gated structural re-pin (`PARENT_REPINNED`) candidate for v0.2 (§9.2).
- **2026-12-21 — `89022bd5f612`, `68e83109b532`, `ea7bf43af1e5` (`AVGRS-Client-Server-Architecture-Plan.md`):** Note stage role-separation tuning trade-offs, claim/submit actor eligibility parity invariant, and initial production identity backlog notes.
- **2026-12-20 — `634924089299`, `29cb15ec8178`, `7f761f216724` (`AVGRS-Client-Server-Architecture-Plan.md`):** Initial client-server split plan, Items 15–20 resolutions, and pre-M4 adversarial review clarifications.
