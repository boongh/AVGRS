# AVGRS Core, Client, Server & Protocol Documentation

Organized, code-verified reference documentation for the field-agnostic AVGRS core state machine, `/api/v1/*` wire protocol, service/server layers, and pure-stdlib client SDK.

- **Last synced commit:** `6fd9a7b9de5cbfea8bc0d44e95aca9f28da87f764ad6e515f976e9deea6696ad` (`2026-12-24`; implemented core last changed at `8642d84978d8` on `2026-12-23`)
- **Protocol / schema version:** `0.2.0` (`PROTOCOL_VERSION` / `SCHEMA_VERSION` in [schemas.py](../../src/avgrs/protocol/schemas.py))
- **Sync cursor:** tracked in [CHANGELOG.md](CHANGELOG.md)

## Document Index

| Document | Contents |
| --- | --- |
| [architecture.md](architecture.md) | Pure core state machine (5 event kinds incl. `PARENT_REPINNED`), `effective_parents`, derived `EXPIRED`/`TAINTED`, `attempt_epoch`, transactional `2xx`-only idempotency & secret-minting tombstones, `max_voids_per_node` replay rules, 3-way gates, `REPIN_REVIEW`, blinding, strict role separation, reputation ledger, and pluggable adapters |
| [wire-protocol.md](wire-protocol.md) | Canonical `/api/v1/*` endpoint table (all 46 `ENDPOINT_SPECS`), headers, query parameters, request/response schemas, error envelope & codes, OpenAPI 3.1 parity, `--test-clock` gating (incl. `/_test/reputation` & `/_test/canaries`), and `/mcp` parity |
| [server-and-service.md](server-and-service.md) | `avgrs.service` & `avgrs.server` architecture, CLI flags, env vars, CORS, `BearerTokenAuthPolicy` & `SqliteTokenAuthPolicy`, claim/submit eligibility parity, `AssignedLeaseScheduler`, `SqliteReputation`, SQLite/LocalFS/InMemory/EDF/Broadcaster adapters, and verification suites |
| [client-sdk.md](client-sdk.md) | Pure-stdlib `avgrs.client` contract, frozen DTOs, exceptions, `AvgrsClient` coverage (32 endpoints incl. re-pins), `LeaseWorker` heartbeat/cancel loop, starter runner/verifier, and HTTP-only `hidden_benchmark` adapter |
| [planned.md](planned.md) | Unimplemented v0.3 hardening plan (§11.1–§11.5 locked, §11.6 draft ideas), post-v0.2 backlog (§10), and graduated `tests/v02/` status |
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
| `avgrs.service` | [src/avgrs/service/](../../src/avgrs/service/) | Transport-agnostic `AvgrsService`, Gate 0 `AuthPolicy` (`BearerTokenAuthPolicy`, `SqliteTokenAuthPolicy`), pure 3-way lifecycle Gates, graph queries, `AssignedLeaseScheduler`, `SqliteReputation`, and pluggable adapter protocols |
| `avgrs.server` | [src/avgrs/server/](../../src/avgrs/server/) | Thin FastAPI REST + optional Streamable HTTP `/mcp` wiring, SSE streaming, CORS opt-in, and CLI launcher |
| `avgrs.client` | [src/avgrs/client/](../../src/avgrs/client/) | 100% Python stdlib HTTP SDK, `LeaseWorker` runtime, starter mini-chess runner/verifier, and HTTP-only `hidden_benchmark` adapter |

## Implementation Status

| Area | Status | Notes |
| --- | --- | --- |
| Pure core (M1-T / M1-I + v0.2 `PARENT_REPINNED`) | Implemented | Verified by [tests/core/](../../tests/core/) |
| Wire protocol & OpenAPI 3.1 (v0.2.0) | Implemented | 46 endpoints; `build_openapi_spec() == load_openapi_spec()` |
| Service & server REST + MCP (M2-I + v0.1.1 + v0.2) | Implemented | Verified by [tests/conformance/](../../tests/conformance/) (incl. optional v0.2 Tier 1/2 profiles), [tests/server/](../../tests/server/), and [tests/service/](../../tests/service/) |
| Client SDK, worker & runners (M3-T / M3-I + re-pin helpers) | Implemented | Pure stdlib; covers 32 endpoints (see [client-sdk.md](client-sdk.md#avgrsclient-endpoint-coverage)) |
| v0.2 auth/onboarding, re-pins, blinding, scheduling & reputation | Implemented | Documented across the main reference docs; see [server-and-service.md](server-and-service.md#v02-swarm-server) and [tests/conformance/README.md](../../tests/conformance/README.md) |
| v0.3 hardening plan (§11.1–§11.5 locked, §11.6 draft ideas) | **Planned (not implemented)** | Tracked in [planned.md](planned.md#v03-planned-hardening-11--post-adversarial-08) |
| Production identity, scale swaps & Rust v1.0 (M4) | **Planned (not implemented)** | Tracked in [planned.md](planned.md#post-v02-backlog-10) |

> **Scope note:** This documentation covers only the implemented core client/server/protocol packages, their contract tests, and (isolated in [planned.md](planned.md) and `Planned / Upcoming` in [CHANGELOG.md](CHANGELOG.md)) planned specifications from [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) and [tests/v02/](../../tests/v02/).
