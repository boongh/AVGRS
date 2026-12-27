# Planned & Upcoming Specifications

Strictly **unimplemented** specifications, unscheduled triage candidates, and post-v0.2 backlog items.

- For the currently active `v0.2.4` patch and live swarm-lab verification matrix, see [active-patch.md](active-patch.md).
- For shipped milestone history (`v0.2`, `v0.2.1`, Admin Observability, `v0.2.3`), see [CHANGELOG.md](CHANGELOG.md) and the 4 code-verified reference docs ([architecture.md](architecture.md), [wire-protocol.md](wire-protocol.md), [server-and-service.md](server-and-service.md), [client-sdk.md](client-sdk.md)).
- Primary architecture plan: [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§10, §12, §14).

## v0.2.5 private beta

See the [v0.2.5 patch plan](v0.2.5-beta.md) for the current feature inventory, administrative API and Observatory changes, host resource limits, and local acceptance checklist. Cloudflare commissioning follows an owner review of the working local deployment. The broader production identity work in §10.1 remains deferred.

## v0.2.2 Hardening Plan (Draft — §12)

> Implemented out of numerical order: `v0.2.3` (§13) shipped ahead of §12. Only dev/test canary seeding (`POST /api/v1/_test/canaries`) and aggregate reporting (`GET /api/v1/admin/canaries/summary`) exist in `src/avgrs/` today.

- **Canary generation:** Explore how research Directions can generate blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved. Generation methods and validation criteria remain open.

## Deferred / Unscheduled Follow-Ups

- Revisit automatic re-pin artifact comparison and small-pool shadow fallback.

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
