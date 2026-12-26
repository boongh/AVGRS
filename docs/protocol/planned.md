# Planned & Upcoming Specifications

Strictly **unimplemented** specifications, unscheduled triage candidates, and post-v0.2 backlog items.

- For the currently active `v0.2.3` patch and live swarm-lab verification matrix, see [active-patch.md](active-patch.md).
- For shipped milestone history (`v0.2`, `v0.2.1`, Admin Observability, `v0.2.3`), see [CHANGELOG.md](CHANGELOG.md) and the 4 code-verified reference docs ([architecture.md](architecture.md), [wire-protocol.md](wire-protocol.md), [server-and-service.md](server-and-service.md), [client-sdk.md](client-sdk.md)).
- Primary architecture plan: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§10, §12, §14).

## v0.2.2 Hardening Plan (Draft — §12)

> Implemented out of numerical order: `v0.2.3` (§13) shipped ahead of §12. Only dev/test canary seeding (`POST /api/v1/_test/canaries`) and aggregate reporting (`GET /api/v1/admin/canaries/summary`) exist in `src/avgrs/` today.

- **Canary generation:** Explore how research Directions can generate blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved. Generation methods and validation criteria remain open.

## v0.2.4 Hardening & Scheduling Plan (Locked — §14)

Primary spec: [AVGRS-Client-Server-Architecture-Plan.md §14](../../AVGRS-Client-Server-Architecture-Plan.md#14-v024-hardening--scheduling-plan).

- **Shadow Quorums, multi-slot scheduling & multi-evidencer hiding (§14.1):** `shadow_overlap_rate` on `SEMANTIC_AUDIT` (and optionally `ACCEPTANCE_REVIEW`), multi-slot `work_assignments` (`slot_idx`) hiding `shadow_extra`, **pending hold** until shadow completion, **independent 3rd tiebreaker** on disagreement with **Neutral fallback** when `pool_size < 4`, and **direct upload + server-side hiding** of partial `EVIDENCE_RUN` attestations for `k >= 2` (including under `OPEN_PICK`; commit-reveal dropped).
- **Asymmetric per-`(Direction, work_kind)` scheduling & `OPEN_PICK` blinding exception (§14.2):** Independent per-Direction `scheduling_policies` (`BLIND_RANDOM` | `DEALT_HAND` | `OPEN_PICK`) for checkers vs. `EVIDENCE_RUN`, server-persisted dealt hands (`dealt_hand_size`, per-window TTL), anonymized `VERIFIED` visibility for `EVIDENCER` actors under `OPEN_PICK`, new **`capability_tags`** expertise filter, and `target_node_id`/`opaque_work_id` on `POST /api/v1/leases/claim` + hand-fetch endpoint.
- **Worker check-in & derived timed shortlist (§14.3):** **Opt-in per Direction** `POST /api/v1/workers/checkin` heartbeat (`60–120s` TTL) and stage-entry-keyed lazy shortlist `[primary, backup_1, backup_2]` with zero background cron.
- **Per-sponsor in-flight WIP cap & fast-fail guard (§14.4):** **Single per-Direction `max_in_flight_per_sponsor`** across `ACTIVE_STAGES` (`PROPOSAL`, `VERIFIED`, `EVIDENCED`), replacing the global `PROPOSAL`-only `max_active_proposals_per_sponsor`, paired with rolling submission rate limit / post-`REJECTED` cooldown.
- **Pre-frontier cooling-off & `disputable_tx_ids` (§14.5):** Prospective `acceptance_finality_delay_sec` enforced in service/storage (`create_node_atomic`, `request_repin_atomic`, `query_frontier`) reusing **`409 PARENT_NOT_ACCEPTED`** with **`details.reason = "COOLING_OFF"`**, plus `NodeDetailResponse.disputable_tx_ids` reusing the `open_dispute_atomic` probe.
- **Graph discoverability, re-pin artifact checks, visibility & cleanup (§14.6):** RFC 6901 `indexed_summary_pointers` validated at Direction creation and write time (**never truncate** — reject non-scalar or oversized strings with `400 SCHEMA_VALIDATION_FAILED`) and exposed as `summaries` on **`/graph`, `/nodes`, and `/frontier`**; artifact-equivalent vs. artifact-changed `PARENT_REPINNED` checks; keep `REJECTED` public & unredacted on the public graph (matching `ACCEPTED`); disambiguate `ARTIFACT_MEDIA_TYPE_MISMATCH` (`400` vs. dedicated `409`); and complete remaining `AvgrsClient` pure-stdlib wrappers.
- **Promoted `v0.2.3` lab triage fixes & version bump (§14.7):** Record `/mcp` errors (`400`, `404`, `429`) in `FrictionRingBuffer`; harden disabled-user `rep_events` (prevent post-disable `TX_ACTIVE` rep resurrection and disabled-seeder `DISPUTE_BOUNTY` payouts); improve MCP UX ergonomics (nested `body` on `claimLease`/`openDispute`, `claimLease` `null` vs. `204` doc parity, unified lease `payload` path, clearer blinded `opaque_work_id`/`tx_ids: []`/tainted-child parent visibility); expand N1 receipt consistency (`"correct": false`), add E2 Direction scope rubrics + live `ATTRIBUTION_REVIEW` verification; and bump `PROTOCOL_VERSION`, `SCHEMA_VERSION`, `pyproject.toml`, and `web/package.json` to `0.2.4`.

## Deferred / Unscheduled Follow-Ups

- **Mechanical mutation clones:** Deferred out of `v0.2.4` to revisit alongside §12 (`v0.2.2`) automated canary generation.
- **Shadow Quorum `pool_size < 4` fallback:** Future-plan note to revisit the Neutral fallback behavior when fewer than 4 sponsors are eligible.
- **Cross-sponsor dispute deduplication:** Deferred / low-urgency (live `v0.2.3` Run `06` resolved 5 simultaneous cross-sponsor disputes cleanly via automatic `SUPERSEDED` transitions).
- **Low-priority / unscheduled (E4, E5):** Multi-step `NOVEL` lineage enforcement and honest proposal drop-off after Round 1.

## Post-v0.2 Backlog (§10 — Not Yet Implemented)

- **§10.1 Production Identity & Governance:** OAuth/OIDC (`identities`), `HttpOnly; Secure; SameSite` browser sessions, OAuth 2.1 / Device Flow for MCP, optional sponsored bot profiles (`POST /api/v1/me/agents`), `direction_admins(direction_id, actor_id, role)`, distributed rate limiting, and auth audit logs.
- **§10.2 Trust Mechanics & Economics:** Quorum floors (`>= 2` reviewers/arbiters), collusion ring detection, appeal ladders/bonds, and public Sybil defenses.
- **§10.3 Infrastructure Scale Swaps:** `PostgresStateStore`, `S3BlobStore` (+ presigned/chunked uploads), Redis `RateLimiter`, fair-share `LeaseScheduler`, multi-node Redis/NATS `EventSink`.
- **§10.4 Milestone M4 (Rust v1.0 & Formal Verification):** Port `core/` (including `PARENT_REPINNED`) to Rust with Kani/Verus proofs and validate against locked `tests/conformance/` (`--features test-clock` compiled out of release builds).
- **§10.5 Open Experiments:** Hybrid Directions, `appeal_cooldown_sec` vs. throughput, `exclude_disputed` heuristics, void-cap calibration, structural parent arity caps, multi-evidencer reconciliation, and SQL recursive CTE scaling at 10k+ nodes.
