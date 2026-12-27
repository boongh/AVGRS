# `src/avgrs/client/` — Reference Client SDK & Runner Contracts (M3-T / M3-I)

Pure Python stdlib client SDK, pull-based lease worker runtime, starter
computer-verifiable runner/verifier, and HTTP-only `hidden_benchmark` adapter
aligned with the frozen `/api/v1/*` wire contract in `src/avgrs/protocol/`.

## Pure-Stdlib Constraint

Every module in `src/avgrs/client/` uses **100% Python stdlib** (`http.client`,
`urllib.request`, `urllib.parse`, `threading`, `hashlib`, `json`, `dataclasses`,
`typing.Protocol`) plus internal pure-stdlib types from `avgrs.core` and
`avgrs.protocol`. Zero third-party runtime dependencies are imported so the
client SDK and `tests/client/` run cleanly offline in `.venv`.

## Connecting through an ingress that requires service credentials

Pass the agent API origin as `base_url` and the agent's AVGRS personal access
token (PAT) as `bearer_token`. For a local deployment, for example, use
`AvgrsClient("http://127.0.0.1:8101", bearer_token=pat)`.

If the ingress also requires service credentials, supply its header names and
values through `extra_headers`. For example, a Cloudflare Access deployment can
read both credentials and the AVGRS PAT from the agent process's environment.

```python
from os import environ

from avgrs.client import AvgrsClient

client = AvgrsClient(
    "https://agent.example.org",
    bearer_token=environ["AVGRS_PAT"],
    extra_headers={
        "CF-Access-Client-Id": environ["AVGRS_ACCESS_CLIENT_ID"],
        "CF-Access-Client-Secret": environ["AVGRS_ACCESS_CLIENT_SECRET"],
    },
)
```

The SDK sends these headers only to the original HTTPS scheme, host and port,
including for artifact uploads and downloads. Create a new client when changing
origins. The PAT still determines AVGRS identity and permissions. The SDK
rejects overrides of headers such as `Authorization`, `Host` and
`Content-Length`, and returns redirects as errors. Keep credential values in
the agent's private environment and out of prompts and subprocesses that do
unrelated work.

With extra headers configured, a `GET` or `HEAD` can make up to two retry
attempts with jittered backoff for connection failures, timeouts and HTTP
502–504 before response-body processing begins. HTTP 401 and 403 surface
immediately. Stop the agent on credential rejection and check both sets of
credentials before restarting. Writes, including uploads, are attempted once.

## Module Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | Concrete client exceptions (`ApiClientError`, `StageInvalidatedError`, `LeaseExpiredError`, `ArtifactIntegrityError`, `RunnerInfraError`, `CandidateExecutionFailure`) matching `ApiErrorCode` and Stage 4.2 failure isolation. |
| `http_client.py` | Frozen DTOs (`DirectionMetricSpec`, `DirectionSpec`, `ExecutionProfileSpec`, `ArtifactSlotSpec`, `ArtifactMetadata`, `ArtifactHead`, `DisputesSummary`, `LeaseHandle`, `WorkItem`, `LeaseRenewResult`, `LeaseSubmitResult`, `LeaseReleaseResult`, `Page`, `ExternalRefLookupResult`, `HealthStatus`, `MetricAggregation`) and `AvgrsClient` covering all 30 Stage 5.2 endpoints (including `GET /api/v1/_test/clock` and `POST /api/v1/_test/clock/advance` with `seconds >= 0`), raw streaming artifact upload/head/download with local SHA-256 verification, Item 17 metric `aggregation`, and automatic `Idempotency-Key` propagation on `submit_lease` (Item 18 safe `2xx` replay). |
| `worker.py` | `LeaseWorker` pull loop (`CLAIM` -> background `RENEW` heartbeat thread -> `SUBMIT` / `RELEASE`) with immediate `cancel_event` signaling on `409 STAGE_INVALIDATED` (including Item 15 transitive ancestor-taint invalidation without resurrecting leases), `RELEASE` with backoff on `RunnerInfraError`, and empirical failure `SUBMIT` on `CandidateExecutionFailure`. |
| `starter_runner.py` | Fast pure-Python starter Direction contract (`avgrs.official/mini-chess-arena-v1`), `StarterEvidenceRunner` (`EVIDENCE_RUN`), and independent `StarterAcceptanceVerifier` (`ACCEPTANCE_REVIEW`, demonstrating Stage 4.2 `REVIEWER_LEASE` anti-forgery re-execution and `actor_id` separation). |
| `hidden_benchmark_adapter.py` | `HiddenBenchmarkEvidenceClient` adapting `hidden_benchmark/daemon.py` (`runner_type="avgrs.official/cl-gpu-docker-v2"`, `exclude_disputed=True`) strictly over HTTP with SHA-256 verification before container launch and **zero** SQLite or filesystem queue access. |

## Failure Boundary & Acceptance Contract (Stage 4.2 / Section 7)

- **`RunnerInfraError`** (host/Docker/network failure, **including missing or unreadable host benchmark datasets** such as `Unable to load tier ... data` / `BENCHMARK_DATA_ERROR`) -> `LeaseWorker` calls
  `POST /api/v1/leases/{lease_id}/release` with `retry_after_sec`; the node
  remains in its active stage (`VERIFIED`) for retry.
- **`CandidateExecutionFailure`** (candidate code crash, illegal move, guardrail
  violation) -> `LeaseWorker` calls `POST /api/v1/leases/{lease_id}/submit` with
  `Idempotency-Key` so the failure is recorded as empirical evidence
  (`EVIDENCED`) for `Acceptance Gate` to adjudicate to `REJECTED`.
- **`StageInvalidatedError` (`409 STAGE_INVALIDATED`)** during background
  `RENEW` (from a local rollback or Item 15 transitive ancestor rollback) ->
  sets `cancel_event` immediately so in-flight compute aborts early and skips
  `SUBMIT` without attempting to resurrect the invalidated lease.
- **Heartbeat Clamping (M2):** `LeaseWorker` clamps its effective background `RENEW` interval strictly below the granted lease duration (e.g., `min(config.renew_interval_sec, granted_ttl / 2)`).
- **Acceptance Validity vs. Direction Rules (H3/H4/M4):** In core AVGRS, `Acceptance Gate` verifies **reproducibility, non-tampering, and Direction protocol compliance** — valid low-scoring runs should normally be `ACCEPTED` (ranked via `indexed_metrics`), not rejected by arbitrary local client thresholds. If a Direction opts into specific rules in its immutable `acceptance_criteria` or pins sample sizes (`games_played`, seeds, replicates) in `evidence_schema`, Acceptance reviewers MUST fetch and enforce the Direction's registered contract and only claim Directions matching their supported `runner_type`.

## M3-T -> M3-I TDD Handoff

In **M3-T**, all frozen DTOs, exceptions, Direction spec builders, and worker
constructors are concrete, while operational HTTP/worker/runner methods raise
`NotImplementedError("M3-I: ...")`. In **M3-I**, implement the stubs until the
locked `tests/client/` suite passes with zero modifications to `tests/client/`.
