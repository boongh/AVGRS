# Client SDK & Runners (`avgrs.client`)

Verified against [src/avgrs/client/](../../src/avgrs/client/).

## Pure-Stdlib Constraint

Every module under `src/avgrs/client/` uses **100% Python stdlib** (`http.client`, `urllib.parse`, `threading`, `hashlib`, `json`, `dataclasses`, `ast`, `tarfile`, `subprocess`, `typing.Protocol`) plus pure-stdlib types from `avgrs.core` and `avgrs.protocol`. Zero third-party runtime dependencies, zero `sqlite3` imports, and zero legacy filesystem queue access.

## Exceptions ([errors.py](../../src/avgrs/client/errors.py))

| Exception | Base | Raised When / Meaning |
| --- | --- | --- |
| `AvgrsClientError` | `Exception` | Base class for all client SDK & runner errors |
| `ApiClientError` | `AvgrsClientError` | Non-2xx HTTP error parsed from `{"error": {code, message, details}}` (also captures `X-Request-Id` if present) |
| `StageInvalidatedError` | `ApiClientError` | `409 STAGE_INVALIDATED` (carries `lease_id`, `pinned_tx_id`); triggers immediate cancellation on heartbeat |
| `LeaseExpiredError` | `ApiClientError` | `409 LEASE_EXPIRED` (carries `lease_id`) |
| `ArtifactIntegrityError` | `AvgrsClientError` | Local SHA-256 mismatch on upload response or downloaded stream |
| `RunnerInfraError` | `AvgrsClientError` | Host/Docker/network/dataset/cancellation fault → `LeaseWorker` calls `RELEASE` with `retry_after_sec` |
| `CandidateExecutionFailure` | `AvgrsClientError` | Candidate crash/guardrail/illegal move → `LeaseWorker` calls `SUBMIT` with empirical failure evidence |

## Frozen DTOs ([http_client.py](../../src/avgrs/client/http_client.py))

`ArtifactSlotSpec`, `ExecutionProfileSpec`, `DirectionMetricSpec` (subclasses `IndexedMetricSpec` with optional `MetricAggregation`), `DirectionSpec` (enforces `acceptance_criteria.mode == "REVIEWER_LEASE"`; includes `role_separation_mode: str = "NONE"`, `proposer_can_evidence: bool | None = None`, `required_acceptance_count: int = 1`, `credit_settlement_mode: str = "ON_TERMINAL"`, `rejected_unseal_delay_sec: float = 0`, `blind_redacted_pointers: tuple[str, ...] = ()`, and `blind_review_leases: bool = False`), `ArtifactMetadata` (with `.to_artifact_ref(slot)`), `ArtifactHead`, `DisputesSummary` (adds `distinct_challenger_count: int = 0` and `oldest_dispute_age_sec: float | None = None`), `LeaseHandle`, `WorkItem` (with `.artifact_by_slot(slot)` and optional `repin: Mapping[str, JsonValue] | None`), `LeaseRenewResult`, `LeaseSubmitResult` (adds `submission_ref: str | None = None`), `LeaseReleaseResult`, `ProposalInformationalEdge`, `AcceptanceInformationalEdge`, `Page[T]`, `ExternalRefLookupResult`, `HealthStatus`.

## `AvgrsClient` Endpoint Coverage

`AvgrsClient` opens a fresh `HTTPConnection`/`HTTPSConnection` per request (avoiding shared socket state between runner and concurrent heartbeat threads, proxies, and redirects).

The optional `extra_headers` mapping carries ingress credentials to the original HTTPS origin only. The SDK protects AVGRS authorization and transport headers, rejects redirects and redacts credentials in error text. With these headers configured it can retry a transient GET or HEAD twice with jitter before consuming the response body. It never automatically retries writes. See the [SDK configuration example](../../src/avgrs/client/README.md).

It covers **61 of 62 endpoints**.
- **System & Test Clock:** `health()`, `get_test_clock()`, `advance_test_clock(seconds)`
- **Directions:** `create_direction`, `list_directions`, `get_direction`, `approve_direction`, `deny_direction`, `archive_direction`, `update_direction_config`
- **Artifacts:** `upload_artifact` (raw streaming + local SHA-256 check), `head_artifact` (returns `exists=False` on `404`), `download_artifact` (streams into `SpooledTemporaryFile`, verifies SHA-256 before writing to `dest` or returning bytes)
- **Nodes, Graph & Refs:** `create_node`, `list_nodes`, `get_frontier`, `get_graph`, `get_node`, `get_node_events`, `get_lineage`, `query_subgraph`, `list_edges`, `lookup_external_ref(uri=...)`
- **Leases:** `claim_lease` (`None` on `204`), `renew_lease`, `submit_lease` (auto-generates UUIDv4 `Idempotency-Key` if omitted), typed helpers (`submit_semantic_audit`, `submit_evidence`, `submit_acceptance_review` [accepts `rejection_scope` (required on `FAIL` in v0.2.3), optional `fault_attestation_indices`], `submit_dispute_review` [accepts optional `dismissal_kind`]), `release_lease` (`retry_after_sec` sent for compatibility; v0.2.3 servers compute item availability from `item_release_delay_sec`)
- **Disputes & Re-Pins:** `open_dispute`, `list_disputes`, `get_dispute`, `request_repin`, `list_repins`

- **Beta administration** uses `admin_overview`, `admin_list_user_tokens`, `admin_revoke_user_token` and `admin_revoke_invite`. Current clients request extended metadata on the older admin endpoints.
- **Other wrappers** include checkin_worker, get_hand, list_open_work, account and onboarding operations, observability, global re-pins, governance and test hooks. Only GET /events/stream lacks a wrapper.

## `LeaseWorker` Runtime ([worker.py](../../src/avgrs/client/worker.py))

Config (`WorkerConfig`): `work_kind`, `worker_id`, `direction_ids`, `runner_types`, `exclude_disputed`, `requested_ttl_sec=300.0`, `renew_interval_sec=60.0`, `poll_interval_sec=2.0`, `infra_retry_after_sec=30.0`.

Execution loop (`run_once()` / `run_forever(max_iterations=...)`):
1. Calls `claim_lease`; returns `WorkerTickStatus.IDLE` on `204`.
2. Spawns a daemon heartbeat thread calling `renew_lease` at `min(renew_interval_sec, min(remaining, requested_ttl_sec) / 2)`. Detects logical test-clock servers when `lease_until - time.time()` falls outside `(0, requested_ttl_sec]` and `health().test_clock_enabled` is `True`, polling `get_test_clock()`.
3. On `StageInvalidatedError`, `LeaseExpiredError`, `ApiClientError`, `OSError`, or `HTTPException` during heartbeat: stores error, sets `cancel_event`, and stops renewing. A renewal rejected with 401 or 403 also stops the polling loop. Replace the rejected credential before restarting the worker.
4. Invokes `handler(work_item, cancel_event)`:
   - `CandidateExecutionFailure` → wraps into `EvidenceRunSubmission` payload for `SUBMIT`.
   - `RunnerInfraError` (or `OSError`/`HTTPException`) → schedules `RELEASE`.
5. Joins heartbeat thread before final HTTP action (never races renew vs. submit/release).
6. If `cancel_event` or `stop()` is set → returns `WorkerTickStatus.CANCELLED` without calling `SUBMIT` or `RELEASE`.
7. Otherwise calls `release_lease` (`RELEASED`) or `submit_lease` (`SUBMITTED`, catching late `StageInvalidatedError`/`LeaseExpiredError` as `CANCELLED`).

## Starter Runner & Verifier ([starter_runner.py](../../src/avgrs/client/starter_runner.py))

- **Direction:** `avgrs.official/mini-chess-arena-v1` (4×4 pawn chess, input slot `bot_source` [`text/x-python`, 256 KiB], output slot `match_transcript` [`application/json`, 1 MiB], metric `win_rate` at `/win_rate` `DESC`).
- **Sandboxed AST interpreter (`_Bot`):** Evaluates a single two-argument plain function (no imports, attribute access, decorators, or user calls; builtins restricted to `sorted`, `len`, `min`, `max`; step budget `1000`).
- **`StarterEvidenceRunner` (`EVIDENCE_RUN`):** Downloads & verifies `bot_source`, runs seeded alternating-color games, uploads `match_transcript` (or `{}` on `CANDIDATE_FAILED` since the output slot is required), and submits evidence.
- **`StarterAcceptanceVerifier` (`ACCEPTANCE_REVIEW`):** Enforces `actor_id` separation (if self-attestation is detected in `handle_work_item`, raises `RunnerInfraError("SELF_ATTESTATION_FORBIDDEN")` so the worker releases the lease cleanly), fetches the registered Direction contract, checks `runner_type`, `games_played`, `seed`, transcript SHA-256, and independently re-executes the match. Rejects tampering (`TAMPERED_EVIDENCE`), protocol violations, `CANDIDATE_FAILED`, and violations of a Direction-registered `min_win_rate` (local `StarterVerifierConfig.min_win_rate` alone does not impose a cutoff).

## HTTP-Only `hidden_benchmark` Adapter ([hidden_benchmark_adapter.py](../../src/avgrs/client/hidden_benchmark_adapter.py))

- **Direction:** `avgrs.official/cl-gpu-docker-v2` (input slot `candidate_bundle` [`application/gzip`, 50 MiB], output slot `telemetry_json` [`application/json`, 10 MiB], metric `primary_score` at `/metrics/primary_score` `DESC`, `exclude_disputed=True`).
- **Security & isolation:**
  - Downloads `candidate_bundle` with `verify_sha256=True` before extraction.
  - Safe `tarfile` extraction restricted to regular files/dirs under `src/`, blocking `..`/symlinks, capped at `10,000` entries and `256 MiB` expanded.
  - Launches air-gapped Docker container (`--network=none --read-only --tmpfs /tmp:size=2g`, named `avgrs-<uuid>` so cancellation runs `docker rm -f <name>`).
  - Requires either `data_dir` (real mode) or `synthetic=True`, never both.
- **Telemetry & failure classification (`_validate_telemetry`, `_infrastructure_failure`):**
  - Verifies `experiment_id == node_id`, `benchmark_mode`, contiguous `tier1..tierN` keys, tier data sources/thresholds, `loader_version == 2`, `source_entry`, and SHA-256 hashes of every candidate `.py` file.
  - Infrastructure errors (missing dataset, `BENCHMARK_DATA_ERROR`, `BENCHMARK_ENVIRONMENT_ERROR`, `BENCHMARK_INFRA_ERROR`, CUDA/driver errors, exit codes `125/126/127/137`, timeouts, cancellations) raise `RunnerInfraError` (`RELEASE`).
  - Candidate failures/aborts upload `telemetry_json` and raise `CandidateExecutionFailure` (`SUBMIT`).

## Verification

```bash
.venv/bin/ruff check src/avgrs/client tests/client
.venv/bin/pytest tests/client/
```

See [tests/client/README.md](../../tests/client/README.md) for the offline `_mock_server.py` contract suite.
