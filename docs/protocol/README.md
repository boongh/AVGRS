# AVGRS Core, Client, Server & Protocol Documentation

Organized, code-verified reference documentation for the field-agnostic AVGRS core state machine, `/api/v1/*` wire protocol, service/server layers, and pure-stdlib client SDK.

- **Last scheduled sync:** `4d905eaf727db73763ee33d1826d31d9b78177a5e03f6b2699466bac8bf35ae2` (`2026-12-27`)
- **Active patch** [v0.2.5 local private beta](v0.2.5-beta.md)
- **Protocol / schema version constants:** `0.2.5` (`PROTOCOL_VERSION` / `SCHEMA_VERSION` in [schemas.py](../../src/avgrs/protocol/schemas.py); `pyproject.toml` and `web/package.json` also `0.2.5`)
- **Sync cursor:** tracked in [CHANGELOG.md](CHANGELOG.md) (maintained via [UPKEEP.md](UPKEEP.md))

## Document Index

| Document | Contents |
| --- | --- |
| [active-patch.md](active-patch.md) | Current patch dashboard (`v0.2.5`), version/coverage truth table, Code-vs-Lab verification matrix, and open triage queue from the latest swarm lab campaign |
| [planned.md](planned.md) | Strictly unimplemented specifications only: §12 `v0.2.2` canary generation draft, unscheduled lab-triage candidates, and post-v0.2 backlog (§10) |
| [CHANGELOG.md](CHANGELOG.md) | Canonical sync cursor and reverse-chronological scoped history (`Implemented` separated from `Spec, Plan & Lab Deltas`) |
| [architecture.md](architecture.md) | Pure core state machine (5 event kinds incl. `PARENT_REPINNED`), `effective_parents`, derived `EXPIRED`/`TAINTED`, `attempt_epoch`, transactional `2xx`-only idempotency & secret-minting tombstones, `max_voids_per_node` replay rules, 3-way gates (incl. N1 receipt consistency, E1 deterministic verifiers, `k=2` acceptance & E2 `ATTRIBUTION_REVIEW`), `REPIN_REVIEW` (N2 `DOER_CHECKER` & `ProgressState`), `role_separation_mode`, blinding/`Visibility`, derived `rep_events` reputation log, dispute policy, release anti-fishing, and pluggable adapters |
| [wire-protocol.md](wire-protocol.md) | Canonical `/api/v1/*` endpoint table (all 62 `ENDPOINT_SPECS`, incl. global `/repins` and 12 Admin operations), headers, query parameters, request/response schemas (incl. `AttributionReviewSubmission`, `ProgressState`, `deterministic_verifier`, mandatory `rejection_scope`), error envelope & codes, OpenAPI 3.1 parity, `--test-clock` gating, visibility isolation, and `/mcp` parity |
| [server-and-service.md](server-and-service.md) | `avgrs.service` & `avgrs.server` architecture (incl. `visibility.py` & deterministic verifier hooks), CLI flags, env vars, CORS, `BearerTokenAuthPolicy` & `SqliteTokenAuthPolicy`, `role_separation_mode` claim/submit eligibility parity, `AssignedLeaseScheduler` & release anti-fishing, `SqliteReputation` (`rep_events`), SQLite/LocalFS/InMemory/EDF/Broadcaster adapters, and verification suites |
| [client-sdk.md](client-sdk.md) | Pure-stdlib `avgrs.client` contract, frozen DTOs, exceptions, `AvgrsClient` coverage (61 of 62 endpoints incl. re-pins & v0.2.4 review options), `LeaseWorker` heartbeat/cancel loop, starter runner/verifier, and HTTP-only `hidden_benchmark` adapter |
| [UPKEEP.md](UPKEEP.md) | Daily automated docs upkeep contract, watched paths, invariant checks, no-op short-circuit, scoped auto-commit rules, and `/schedule` prompt |

## Module Boundaries & Dependency Direction

```text
server -> service -> {protocol, core}
client -> {protocol, core}   (pure stdlib HTTP; zero server/service imports)
```

| Package | Path | Responsibility & Purity Constraint |
| --- | --- | --- |
| `avgrs.core` | [src/avgrs/core/](../../src/avgrs/core/) | Pure, zero-I/O, zero wall-clock state machine (incl. `PARENT_REPINNED` & `effective_parents`), projection, lineage/taint, RFC 6901 metrics, and `ExternalRef` normalization |
| `avgrs.protocol` | [src/avgrs/protocol/](../../src/avgrs/protocol/) | Frozen `/api/v1/*` error codes (`ApiErrorCode`), JSON Schema 2020-12 definitions, 62 `ENDPOINT_SPECS`, and shipped `openapi.json` |
| `avgrs.service` | [src/avgrs/service/](../../src/avgrs/service/) | Transport-agnostic `AvgrsService`, Gate 0 `AuthPolicy` (`BearerTokenAuthPolicy`, `SqliteTokenAuthPolicy`), pure 3-way lifecycle Gates + deterministic verifier hooks, graph queries, `AssignedLeaseScheduler`, `SqliteReputation` (`rep_events`), per-reader `Visibility`, admin observability, and pluggable adapter protocols |
| `avgrs.server` | [src/avgrs/server/](../../src/avgrs/server/) | Thin FastAPI REST + optional Streamable HTTP `/mcp` wiring, SSE streaming, CORS opt-in, and CLI launcher |
| `avgrs.client` | [src/avgrs/client/](../../src/avgrs/client/) | 100% Python stdlib HTTP SDK, `LeaseWorker` runtime, starter mini-chess runner/verifier, and HTTP-only `hidden_benchmark` adapter |

## Implementation Status

| Area | Status | Notes |
| --- | --- | --- |
| Pure core (M1-T / M1-I + v0.2 `PARENT_REPINNED`) | Implemented | Verified by [tests/core/](../../tests/core/) |
| Wire protocol & OpenAPI 3.1 (`v0.2.5` schemas; version constants `0.2.5`) | Implemented | 62 endpoints; `build_openapi_spec() == load_openapi_spec()` |
| Service & server REST + MCP (M2-I through v0.2.5) | Implemented | Verified by [tests/conformance/](../../tests/conformance/), [tests/server/](../../tests/server/), [tests/service/](../../tests/service/), [tests/test_observability_api.py](../../tests/test_observability_api.py), [tests/v02/](../../tests/v02/), [tests/v021/](../../tests/v021/), [tests/v023/](../../tests/v023/), [tests/v024/](../../tests/v024/) and [tests/v025/](../../tests/v025/) |
| Client SDK, worker & runners (M3-T / M3-I + v0.2.5 helpers) | Implemented | Pure stdlib; covers 61 of 62 endpoints (see [client-sdk.md](client-sdk.md#avgrsclient-endpoint-coverage)) |
| Active patch (v0.2.5) | Implemented | See [local acceptance and rollout](v0.2.5-beta.md) |
| v0.2.2 draft (§12 canary generation), lab-triage candidates | **Planned (not implemented)** | Tracked in [planned.md](planned.md) |
| Production identity, scale swaps & Rust v1.0 (M4) | **Planned (not implemented)** | Tracked in [planned.md](planned.md#post-v02-backlog-10--not-yet-implemented) |

> **Scope note:** This documentation covers only the implemented core client/server/protocol packages, their contract tests, active patch verification status in [active-patch.md](active-patch.md), and planned specifications isolated in [planned.md](planned.md) and `Spec, Plan & Lab Deltas` in [CHANGELOG.md](CHANGELOG.md).
