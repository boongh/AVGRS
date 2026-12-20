# Locked M3-T Test Suite (`tests/client/`)

This test suite defines the **locked TDD contract** for **Milestone M3
(Reference Client SDK, Lease Worker & Runners)** from
`AVGRS-Client-Server-Architecture-Plan.md` (Stages 4 & 5).

## Rules for M3-I Implementation

- **Do NOT modify** any file under `tests/client/`.
- **Do NOT alter** public DTOs, exception classes, error mappings, constants,
  or method signatures in `src/avgrs/client/`.
- Keep `src/avgrs/client/` **100% pure Python stdlib** (zero third-party
  runtime dependencies; zero `sqlite3` or legacy filesystem queue coupling in
  `hidden_benchmark_adapter.py`).
- Implement the M3-I stubs in:
  - `src/avgrs/client/http_client.py`
  - `src/avgrs/client/worker.py`
  - `src/avgrs/client/starter_runner.py`
  - `src/avgrs/client/hidden_benchmark_adapter.py`

## Test Modules

| File | Coverage |
| --- | --- |
| `_mock_server.py` | Pure-stdlib `http.server.ThreadingHTTPServer` local mock server implementing the Stage 5.1/5.2 `/api/v1/*` wire contract 100% offline (including `GET /api/v1/_test/clock`, `POST /api/v1/_test/clock/advance` with `seconds >= 0`, Item 15 transitive stage-lease invalidation leaving `DISPUTE_REVIEW` leases intact, Item 18 `2xx`-only idempotency replay precedence, and scripted fault injection). |
| `test_http_client.py` | Test clock read/`advance(0)`/`404` guard, Direction CRUD, Item 17 `indexed_metrics` `aggregation` serialization & immutable field guards, streaming raw-byte artifact upload/head/download + SHA-256 integrity checks, cursor pagination, structured `ApiClientError` parsing, automatic `Idempotency-Key` propagation + Item 18 replay-after-rollback & non-cached `4xx`, and frontier/graph/lineage/subgraph/edges/external-refs/dispute queries. |
| `test_lease_worker.py` | Full `CLAIM -> RENEW heartbeat -> SUBMIT` lifecycle, `204 No Content` idle handling, early cancellation on `409 STAGE_INVALIDATED` (including Item 15 transitive ancestor rollback invalidating a descendant lease with fresh claim on next tick) / `409 LEASE_EXPIRED`, graceful `RELEASE` with backoff on `RunnerInfraError`, empirical failure `SUBMIT` on `CandidateExecutionFailure`, and clean `stop()` shutdown. |
| `test_runners.py` | `StarterEvidenceRunner` + independent `StarterAcceptanceVerifier` (`REVIEWER_LEASE` `actor_id` separation & tampered evidence rejection) and `HiddenBenchmarkEvidenceClient` (`runner_type="avgrs.official/cl-gpu-docker-v2"`, `exclude_disputed=True`, SHA-256 verification before container launch, failure isolation, zero SQLite/file-queue coupling). |

## Verification Commands

```bash
.venv/bin/ruff check src/avgrs/client tests/client
.venv/bin/pytest tests/client/
```
