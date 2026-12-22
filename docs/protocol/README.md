# AVGRS Core, Client, Server & Protocol Documentation

Organized, code-verified reference documentation for the field-agnostic AVGRS core state machine, `/api/v1/*` wire protocol, service/server layers, and pure-stdlib client SDK.

- **Last synced commit:** `282db8f37dd6d78acdb8203f868ba4bb139a452a68cbcb146a769752a22f5651` (`2026-12-22`)
- **Protocol / schema version:** `0.1.0` (`PROTOCOL_VERSION` / `SCHEMA_VERSION` in [schemas.py](../../src/avgrs/protocol/schemas.py)) with additive v0.1.1 observability & audit endpoints
- **Sync cursor:** tracked in [CHANGELOG.md](CHANGELOG.md)

## Document Index

| Document | Contents |
| --- | --- |
| [architecture.md](architecture.md) | Pure core state machine, event log, derived `EXPIRED`/`TAINTED` semantics, `attempt_epoch`, transactional `2xx`-only idempotency, `max_voids_per_node` replay rules, 3-way gates, pluggable adapters, and failure isolation |
| [wire-protocol.md](wire-protocol.md) | Canonical `/api/v1/*` endpoint table (all 35 `ENDPOINT_SPECS`), headers, query parameters, request/response schemas, error envelope & codes, OpenAPI 3.1 parity, `--test-clock` gating, and `/mcp` parity |
| [server-and-service.md](server-and-service.md) | `avgrs.service` & `avgrs.server` architecture, CLI flags, env vars, CORS, auth policy & eligibility parity, SQLite/LocalFS/InMemory/EDF/Broadcaster adapters, and verification suites |
| [client-sdk.md](client-sdk.md) | Pure-stdlib `avgrs.client` contract, frozen DTOs, exceptions, `AvgrsClient` coverage, `LeaseWorker` heartbeat/cancel loop, starter runner/verifier, and HTTP-only `hidden_benchmark` adapter |
| [planned.md](planned.md) | **Unimplemented** v0.2 specifications (§9.1–§9.3), locked `tests/v02/` contract suite, and post-v0.2 backlog |
| [CHANGELOG.md](CHANGELOG.md) | Reverse-chronological scoped commit history (implemented core separated from `Planned / Upcoming`) |

## Module Boundaries & Dependency Direction

```text
server -> service -> {protocol, core}
client -> {protocol, core}   (pure stdlib HTTP; zero server/service imports)
```

| Package | Path | Responsibility & Purity Constraint |
| --- | --- | --- |
| `avgrs.core` | [src/avgrs/core/](../../src/avgrs/core/) | Pure, zero-I/O, zero wall-clock state machine, projection, lineage/taint, RFC 6901 metrics, and `ExternalRef` normalization |
| `avgrs.protocol` | [src/avgrs/protocol/](../../src/avgrs/protocol/) | Frozen `/api/v1/*` error codes (`ApiErrorCode`), JSON Schema 2020-12 definitions, `ENDPOINT_SPECS`, and shipped `openapi.json` |
| `avgrs.service` | [src/avgrs/service/](../../src/avgrs/service/) | Transport-agnostic `AvgrsService`, Gate 0 `AuthPolicy`, pure 3-way lifecycle Gates, graph queries, and pluggable adapter protocols + v0.1/v0.1.1 implementations |
| `avgrs.server` | [src/avgrs/server/](../../src/avgrs/server/) | Thin FastAPI REST + optional Streamable HTTP `/mcp` wiring, SSE streaming, CORS opt-in, and CLI launcher |
| `avgrs.client` | [src/avgrs/client/](../../src/avgrs/client/) | 100% Python stdlib HTTP SDK, `LeaseWorker` runtime, starter mini-chess runner/verifier, and HTTP-only `hidden_benchmark` adapter |

## Implementation Status

| Area | Status | Notes |
| --- | --- | --- |
| Pure core (M1-T / M1-I) | Implemented | Verified by [tests/core/](../../tests/core/) |
| Wire protocol & OpenAPI 3.1 (M2-T + v0.1.1) | Implemented | 35 endpoints; `build_openapi_spec() == load_openapi_spec()` |
| Service & server REST + MCP (M2-I + v0.1.1) | Implemented | Verified by [tests/conformance/](../../tests/conformance/), [tests/server/](../../tests/server/), and [tests/service/](../../tests/service/) |
| Client SDK, worker & runners (M3-T / M3-I) | Implemented | Pure stdlib; covers the 30 Stage 5.2 endpoints (see [client-sdk.md](client-sdk.md#avgrsclient-endpoint-coverage)) |
| v0.2 auth, re-pin & anti-collusion scheduling | **Planned (not implemented)** | Locked TDD suite in [tests/v02/](../../tests/v02/); see [planned.md](planned.md) |
| Production identity, scale swaps & Rust v1.0 (M4) | **Planned (not implemented)** | Tracked in [planned.md](planned.md#post-v02-backlog) |

> **Scope note:** This documentation covers only the implemented core client/server/protocol packages, their contract tests, and (isolated in [planned.md](planned.md) and `Planned / Upcoming` in [CHANGELOG.md](CHANGELOG.md)) planned specifications from [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) and [tests/v02/](../../tests/v02/).
