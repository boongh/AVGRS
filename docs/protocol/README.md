# AVGRS Core, Client, Server & Protocol Documentation

Organized, code-verified reference documentation for the field-agnostic AVGRS core state machine, `/api/v1/*` wire protocol, service/server layers, and pure-stdlib client SDK.

- **Last synced commit:** `d1bd1cda07b6d7b496c512f7d130f904c13755bb312a48f8b7d2f5f07f3450ba` (`2026-12-25`)
- **Protocol / schema version:** `0.2.1` (`PROTOCOL_VERSION` / `SCHEMA_VERSION` in [schemas.py](../../src/avgrs/protocol/schemas.py))
- **Sync cursor:** tracked in [CHANGELOG.md](CHANGELOG.md)

## Document Index

| Document | Contents |
| --- | --- |
| [architecture.md](architecture.md) | Pure core state machine (5 event kinds incl. `PARENT_REPINNED`), `effective_parents`, derived `EXPIRED`/`TAINTED`, `attempt_epoch`, transactional `2xx`-only idempotency & secret-minting tombstones, `max_voids_per_node` replay rules, 3-way gates (incl. `k=2` acceptance & fault attribution), `REPIN_REVIEW`, `role_separation_mode`, blinding/`Visibility`, 14-kind reputation ledger, dispute policy, and pluggable adapters |
| [wire-protocol.md](wire-protocol.md) | Canonical `/api/v1/*` endpoint table (all 46 `ENDPOINT_SPECS`), headers, query parameters, request/response schemas (v0.2.1 `RoleSeparationMode`, `EvidenceWorkContext`, `dismissal_kind`, `rejection_scope`), error envelope & codes, OpenAPI 3.1 parity, `--test-clock` gating, visibility isolation, and `/mcp` parity |
| [server-and-service.md](server-and-service.md) | `avgrs.service` & `avgrs.server` architecture (incl. `visibility.py`), CLI flags, env vars, CORS, `BearerTokenAuthPolicy` & `SqliteTokenAuthPolicy`, `role_separation_mode` claim/submit eligibility parity, `AssignedLeaseScheduler`, `SqliteReputation`, SQLite/LocalFS/InMemory/EDF/Broadcaster adapters, and verification suites |
| [client-sdk.md](client-sdk.md) | Pure-stdlib `avgrs.client` contract, frozen DTOs, exceptions, `AvgrsClient` coverage (32 endpoints incl. re-pins & v0.2.1 review options), `LeaseWorker` heartbeat/cancel loop, starter runner/verifier, and HTTP-only `hidden_benchmark` adapter |
| [planned.md](planned.md) | Graduated v0.2/v0.2.1 status, unimplemented §11.6 draft ideas, §12 v0.2.2 hardening draft (canary generation), §13 v0.2.3 priorities, and post-v0.2 backlog (§10) |
| [CHANGELOG.md](CHANGELOG.md) | Reverse-chronological scoped commit history (implemented core separated from `Planned / Upcoming`) |

## Module Boundaries & Dependency Direction

```text
server -> service -> {protocol, core}
client -> {protocol, core}   (pure stdlib HTTP; zero server/service imports)
```

| Package | Path | Responsibility & Purity Constraint |
| --- | --- | --- |
| `avgrs.core` | [src/avgrs/core/](../../src/avgrs/core/) | Pure, zero-I/O, zero wall-clock state machine (incl. `PARENT_REPINNED` & `effective_parents`), projection, lineage/taint, RFC 6901 metrics, and `ExternalRef` normalization |
| `avgrs.protocol` | [src/avgrs/protocol/](../../src/avgrs/protocol/) | Frozen `/api/v1/*` error codes (`ApiErrorCode`), JSON Schema 2020-12 definitions, 46 `ENDPOINT_SPECS`, and shipped `openapi.json` |
| `avgrs.service` | [src/avgrs/service/](../../src/avgrs/service/) | Transport-agnostic `AvgrsService`, Gate 0 `AuthPolicy` (`BearerTokenAuthPolicy`, `SqliteTokenAuthPolicy`), pure 3-way lifecycle Gates, graph queries, `AssignedLeaseScheduler`, `SqliteReputation`, per-reader `Visibility`, and pluggable adapter protocols |
| `avgrs.server` | [src/avgrs/server/](../../src/avgrs/server/) | Thin FastAPI REST + optional Streamable HTTP `/mcp` wiring, SSE streaming, CORS opt-in, and CLI launcher |
| `avgrs.client` | [src/avgrs/client/](../../src/avgrs/client/) | 100% Python stdlib HTTP SDK, `LeaseWorker` runtime, starter mini-chess runner/verifier, and HTTP-only `hidden_benchmark` adapter |

## Implementation Status

| Area | Status | Notes |
| --- | --- | --- |
| Pure core (M1-T / M1-I + v0.2 `PARENT_REPINNED`) | Implemented | Verified by [tests/core/](../../tests/core/) |
| Wire protocol & OpenAPI 3.1 (v0.2.1) | Implemented | 46 endpoints; `build_openapi_spec() == load_openapi_spec()` |
| Service & server REST + MCP (M2-I + v0.1.1 + v0.2 + v0.2.1) | Implemented | Verified by [tests/conformance/](../../tests/conformance/) (incl. optional v0.2/v0.2.1 profiles), [tests/server/](../../tests/server/), and [tests/service/](../../tests/service/) |
| Client SDK, worker & runners (M3-T / M3-I + v0.2.1 helpers) | Implemented | Pure stdlib; covers 32 endpoints (see [client-sdk.md](client-sdk.md#avgrsclient-endpoint-coverage)) |
| v0.2 & v0.2.1 swarm auth, re-pins, review, reputation & privacy | Implemented | Documented across the main reference docs; see [server-and-service.md](server-and-service.md#v02-swarm-server) and [tests/conformance/README.md](../../tests/conformance/README.md) |
| v0.2.1+ draft ideas (§11.6), v0.2.2 draft (§12) and v0.2.3 priorities (§13) | **Planned (not implemented)** | Tracked in [planned.md](planned.md) |
| Production identity, scale swaps & Rust v1.0 (M4) | **Planned (not implemented)** | Tracked in [planned.md](planned.md#post-v02-backlog-10) |

> **Scope note:** This documentation covers only the implemented core client/server/protocol packages, their contract tests, and (isolated in [planned.md](planned.md) and `Planned / Upcoming` in [CHANGELOG.md](CHANGELOG.md)) planned specifications from [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) and [tests/v02/](../../tests/v02/).
