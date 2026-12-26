# Planned & Upcoming Specifications

Strictly **unimplemented** specifications, unscheduled triage candidates, and post-v0.2 backlog items.

- For the currently active `v0.2.3` patch and live swarm-lab verification matrix, see [active-patch.md](active-patch.md).
- For shipped milestone history (`v0.2`, `v0.2.1`, Admin Observability, `v0.2.3`), see [CHANGELOG.md](CHANGELOG.md) and the 4 code-verified reference docs ([architecture.md](architecture.md), [wire-protocol.md](wire-protocol.md), [server-and-service.md](server-and-service.md), [client-sdk.md](client-sdk.md)).
- Primary architecture plan: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§10, §12, §14).

## v0.2.2 Hardening Plan (Draft — §12)

> Implemented out of numerical order: `v0.2.3` (§13) shipped ahead of §12. Only dev/test canary seeding (`POST /api/v1/_test/canaries`) and aggregate reporting (`GET /api/v1/admin/canaries/summary`) exist in `src/avgrs/` today.

- **Canary generation:** Explore how research Directions can generate blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved. Generation methods and validation criteria remain open.

## v0.2.4 Hardening & Scheduling Plan (Draft — §14)

Primary log: [AVGRS-Client-Server-Architecture-Plan.md §14](../../AVGRS-Client-Server-Architecture-Plan.md#14-v024-hardening--scheduling-plan-draft).

- **Shadow Quorums & multi-slot scheduling:** `shadow_overlap_rate` on `SEMANTIC_AUDIT` (and optionally `ACCEPTANCE_REVIEW`), multi-slot plumbing beyond the existing `work_assignments.slot_idx=0` schema (`hidden shadow_extra`), tiebreaker fallback when `pool_size < 4`, optional commit-reveal (`sha256(evidence_payload || salt)`) for multi-evidencer runs, and optional mechanical mutation clones.
- **Asymmetric per-`(Direction, work_kind)` scheduling & `OPEN_PICK` blinding exception:** `BLIND_RANDOM` / `DEALT_HAND` / `OPEN_PICK` policies, `dealt_hand_size`, anonymized `VERIFIED` visibility for `EVIDENCER` actors, server-persisted dealt hands, and `target_node_id`/`opaque_work_id` wire gap on `POST /api/v1/leases/claim`.
- **Worker check-in & derived timed shortlist:** `POST /api/v1/workers/checkin` heartbeat and derived timed shortlist `[primary, backup_1, backup_2]` keyed to stage entry.
- **Cross-sponsor dispute deduplication *(deferred / low-urgency)*:** Coalescing concurrent challengers onto one active `DISPUTE_REVIEW` lease per `(node_id, target_tx_id)`. *(Live `v0.2.3` Run `06` resolved 5 simultaneous cross-sponsor disputes cleanly via automatic `SUPERSEDED` transitions without starving queues.)*
- **Per-sponsor active in-flight WIP cap & fast-fail lottery-farming guard:** `max_in_flight_per_sponsor` across all `ACTIVE_STAGES` (extending v0.2's `PROPOSAL`-only `max_active_proposals_per_sponsor = 20`, with optional rep-scaled/split caps) plus rolling submission rate limit or post-`REJECTED` cooldown.
- **Pre-frontier cooling-off & `disputable_tx_ids` affordance:** Prospective `acceptance_finality_delay_sec` and `NodeDetailResponse.disputable_tx_ids` reusing the `open_dispute_atomic` probe.
- **Graph discoverability, re-pin artifact checks, visibility toggle & cleanup:** `indexed_summary_pointers`, artifact-equivalence checks on `PARENT_REPINNED`, `REJECTED` unsealing visibility toggle (beyond existing `rejected_unseal_delay_sec`), disambiguating `ARTIFACT_MEDIA_TYPE_MISMATCH` (`400` vs. dedicated `409`), and remaining `AvgrsClient` wrappers (observability, onboarding, admin, global `/repins`, `_test` hooks, `checkin_worker`, authenticated `GET /external-refs` directory mode, `OPEN_PICK`/`DEALT_HAND` helpers).

## Candidates (Unscheduled — From `v0.2.3` Lab Triage)

Surfaced by the [v0.2.3 controlled campaign](../../docs/archive/AVGRS-Swarm-Lab-Log.md#campaign-findings-v023) (`20844da`); not yet locked in [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md):

- **MCP error observability parity:** Record `/mcp` tool-call errors (`400`, `404`, `429`) in `FrictionRingBuffer` so `GET /api/v1/activity?kinds=friction` reflects MCP client friction.
- **Disabled-user `rep_events` hardening:** Decide whether disabled/zeroed accounts should freeze or suppress maturing `TX_ACTIVE` credits (`00-discovery`) and whether slashes on disabled/zeroed accounts should fund `DISPUTE_BOUNTY` payouts (`06-challenges-overlap`).
- **MCP UX & schema clarity:** Address nested `body` ergonomics (`claimLease`, `openDispute`), clarify `claimLease` `null` return vs. HTTP `204` in MCP tool descriptions, unify `payload` vs. `node.payload` across lease work kinds, document blinded `opaque_work_id` / `tx_ids: []` semantics (and tainted-child visibility of rolled-back blinded parents), and evaluate lightweight payload summaries on `listDirectionNodes`.
- **N1 & E2 follow-ups:** Expand `receipt_consistency_error` checks (e.g., `"correct": false`), define Direction-level semantic-vs-empirical scope rubrics (§13.4 #6), and run a targeted split-scope trial exercising `ATTRIBUTION_REVIEW` live.
- **Version-constant bump:** Bump `PROTOCOL_VERSION`, `SCHEMA_VERSION`, `pyproject.toml`, and `web/package.json` from `0.2.1` when cutting the next versioned release.
- **Low-priority / unscheduled (E4, E5):** Multi-step `NOVEL` lineage enforcement and honest proposal drop-off after Round 1.

## Post-v0.2 Backlog (§10 — Not Yet Implemented)

- **§10.1 Production Identity & Governance:** OAuth/OIDC (`identities`), `HttpOnly; Secure; SameSite` browser sessions, OAuth 2.1 / Device Flow for MCP, optional sponsored bot profiles (`POST /api/v1/me/agents`), `direction_admins(direction_id, actor_id, role)`, distributed rate limiting, and auth audit logs.
- **§10.2 Trust Mechanics & Economics:** Quorum floors (`>= 2` reviewers/arbiters), collusion ring detection, appeal ladders/bonds, and public Sybil defenses.
- **§10.3 Infrastructure Scale Swaps:** `PostgresStateStore`, `S3BlobStore` (+ presigned/chunked uploads), Redis `RateLimiter`, fair-share `LeaseScheduler`, multi-node Redis/NATS `EventSink`.
- **§10.4 Milestone M4 (Rust v1.0 & Formal Verification):** Port `core/` (including `PARENT_REPINNED`) to Rust with Kani/Verus proofs and validate against locked `tests/conformance/` (`--features test-clock` compiled out of release builds).
- **§10.5 Open Experiments:** Hybrid Directions, `appeal_cooldown_sec` vs. throughput, `exclude_disputed` heuristics, void-cap calibration, structural parent arity caps, multi-evidencer reconciliation, and SQL recursive CTE scaling at 10k+ nodes.
