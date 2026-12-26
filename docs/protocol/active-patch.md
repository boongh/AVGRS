# Active Patch & Verification Status

Single dashboard for the currently active protocol patch, code-verified version constants, live swarm-lab verification coverage, and open triage items. Historical shipped patches live in [CHANGELOG.md](CHANGELOG.md); strictly unimplemented future work lives in [planned.md](planned.md).

- **Active patch:** `v0.2.3` (§13 hardening + v0.2+ Admin Observability & Observatory UI; shipped ahead of unimplemented §12 `v0.2.2`)
- **Last synced commit:** `20844da956564e1f7de903612803126b0dcd2824cf60fa8ea966b31bb3125c38` (`2026-12-27`)
- **Latest lab campaign:** [v0.2.3 controlled campaign](../../docs/archive/AVGRS-Swarm-Lab-Log.md#v023-controlled-campaign) — 8 runs, **550/550 turns `ok`**, **0 false acceptances** (`20844da`)

## Version & Coverage Truth Table

| Surface | Source | Current Value | Notes |
| --- | --- | --- | --- |
| Implemented feature level | `src/avgrs/` | `v0.2.3` | §13 hardening + Admin Observability (`903dd87`..`0e0c25d`) |
| `PROTOCOL_VERSION` | [schemas.py](../../src/avgrs/protocol/schemas.py) | `0.2.1` | Unbumped pending release bump |
| `SCHEMA_VERSION` | [schemas.py](../../src/avgrs/protocol/schemas.py) | `0.2.1` | Unbumped pending release bump |
| Python package version | [pyproject.toml](../../pyproject.toml) | `0.2.1` | Unbumped pending release bump |
| Observatory UI version | [web/package.json](../../web/package.json) | `0.2.1` | Unbumped pending release bump |
| Wire endpoints (`ENDPOINT_SPECS`) | [schemas.py](../../src/avgrs/protocol/schemas.py) | `55` | `build_openapi_spec() == load_openapi_spec()` is `True` |
| Client SDK coverage (`AvgrsClient`) | [http_client.py](../../src/avgrs/client/http_client.py) | `32 / 55` | See gaps in [client-sdk.md](client-sdk.md#avgrsclient-endpoint-coverage) |

## v0.2.3 Work-Item Matrix

| Item | Code Status | Lab Status | Notes |
| --- | --- | --- | --- |
| **N2** Re-pin eligibility (`DOER_CHECKER`) & `ProgressState` | Implemented (`c254412`) | **Verified** (`02a`, `02b`) | `02a` completed the first end-to-end rollback → `k=2` re-acceptance → `PARENT_REPINNED` untainting by Round 5; `02b` reported `BLOCKED` (`eligible_sponsor_count=0`) across all 10 rounds under `STRICT_NODE`. |
| **E3** Work progress instrumentation (`work_progress_metrics`, `adminGetScheduler`) | Implemented (`c254412`) | **Verified** (`00`–`06`) | Cleanly separated round-cutoff backlog (`READY`), `idle_cooldown_sec=120s` stalls (`WAITING`), and structural exhaustion (`BLOCKED`). |
| **E1** Optional `deterministic_verifier` hooks | Implemented (`225377e`) | **Verified** (`03`) | `array-math` eliminated shared-error false acceptances (`0` false accepts, `0` false rejects; `9` vs. `5` true accepts in v0.2.1) with zero retry-loop stalls. Preventive-only: `400` rejection lets the auditor pivot to `FAIL` for credit with no slash. |
| **N1** Receipt consistency (`receipt_consistency_error`) | Implemented (`225377e`) | **Partial** (`01`) | Blocked `match`/`passed`/`valid`/`ok`/`compatible: false` on `PASS`, but missed synonym `"correct": false` (`0997438e`) and cannot catch dishonest `"passed": true` or prose-only receipts. |
| **§13.3** Derived `rep_events` log (replacing `rep_ledger`) | Implemented (`903dd87`) | **Verified w/ edge cases** (`00`–`06`) | Chronological folding, target-only slashes, and dispute bounties worked live; exposed two disabled-seeder edge cases (see triage below). |
| **E2** Mandatory `rejection_scope` (`UNDETERMINED`) + `ATTRIBUTION_REVIEW` | Implemented (`903dd87`) | **Partial** (`01`) | Confirmation slashing worked when both reviewers picked `HYPOTHESIS_INVALID` (`d451956c`, `-6.0` on `honest-4`), but without Direction scope rubrics Luna reviewers still picked `EMPIRICAL_FAILURE` (`7391245f`, `dc39c1af`). `0` `ATTRIBUTION_REVIEW` leases opened (all rejections unanimous). |
| **§13.5** Release anti-fishing (`item_release_delay_sec`, release/reclaim cooldowns) | Implemented (`c254412`) | **Unit-only** (`0` live releases) | Zero natural lease releases across 550 turns (zero honest throughput drag); behavior covered by [tests/v023/](../../tests/v023/). |
| **N3** Canary coverage & discrimination | Calibrated (`05`) | **Verified** (`05`) | Canary resolution tripled from `2/10` (v0.2.1 `07`) to `6/10`, sampling all 5 sponsors and issuing a live `-6.0` `CANARY_SLASH` to `honest-3`. |
| **v0.2+** Admin Observability & Observatory UI | Implemented (`f68d34a`..`aa84b8c`) | **Verified** (`00`–`06`) | `adminGetScheduler` powered live E3 telemetry; note `/mcp` errors currently bypass `FrictionRingBuffer`. |
| **Dispute overlap** (simultaneous cross-sponsor challenges) | Existing v0.2.1 rules | **Verified** (`06`) | Five concurrent disputes on `8a682ad3` resolved cleanly via automatic `SUPERSEDED` transitions without queue starvation. |

## Open Findings & Triage Queue (From `v0.2.3` Lab Campaign)

Distilled from [AVGRS-Swarm-Lab-Log.md (`v0.2.3 controlled campaign`)](../../docs/archive/AVGRS-Swarm-Lab-Log.md#campaign-findings-v023); promoted into the locked `v0.2.4` plan in [planned.md](planned.md#v024-hardening--scheduling-plan-locked--14):

### Protocol, Accounting & Observability Gaps
- **MCP errors missing from `FrictionRingBuffer` (`00`):** `/mcp` tool-call errors (`400`, `404`, `429`) bypass the REST friction recorder, leaving `GET /api/v1/activity?kinds=friction` empty (`0` events) across all MCP runs.
- **Disabled-user `rep_events` edge cases (`00`, `06`):**
  - Pre-disable `TX_ACTIVE` credits matured after disable/zeroing, raising disabled seeders (`seed-2..4`) from `0.0` to `3.0` displayed rep (`disabled_at` still kept them out of draws).
  - Overturning an acceptance signed by disabled/zeroed seeders (`seed-4`, `seed-5`) still minted a `+10.0` `DISPUTE_BOUNTY` because chronological folding evaluated the slash at the original contribution timestamp before the later `-30.0` `INIT`.
- **N1 receipt consistency synonym gap (`01`):** `receipt_consistency_error` did not check `"correct": false` (`0997438e`).
- **E2 Direction scope rubrics & live `ATTRIBUTION_REVIEW` gap (`01`):** Faulty auditors still received `+2.0` credit when reviewers chose `EMPIRICAL_FAILURE` in the absence of Direction-level scope rubrics (§13.4 #6). `ATTRIBUTION_REVIEW` (`0` live triggers across 550 turns) still needs a controlled split-scope run.

### MCP & Discovery UX Friction (`00`, `01`, `02a`, `02b`, `04`, `06`)
- **Nested `body` wrapper:** Both Luna and Sol agents repeatedly tripped on `claimLease` (placing `worker_id` at top level) and `openDispute` (missing `target_tx_id` nested inside `body`).
- **`claimLease` empty-queue doc mismatch:** Returns `null` over MCP while its tool description documents HTTP `204` (triggered a local `Object.keys(null)` error in `00`).
- **Asymmetric lease payload path:** `EVIDENCE_RUN` exposes the hypothesis only under `node.payload`, while blinded `SEMANTIC_AUDIT` and `ACCEPTANCE_REVIEW` also expose top-level `payload`.
- **Blinded `opaque_work_id` & rolled-back parent confusion:** Agents repeatedly called `getNode(lease.node_id)` on blinded leases (`404`), noted hidden parent composition lineage and undocumented `tx_ids: []`, and saw `404` when inspecting a rolled-back blinded parent of a tainted child (`02b`).
- **`listDirectionNodes` omits payloads:** Drove ~568 `getNode` calls in `00-discovery`, and agents had to infer the loose JSON-string `claim` schema from pre-seeded examples.

### Calibration Conclusions
- **Small-swarm throttling:** `WAITING` stalls came from `idle_cooldown_sec=120s` after expired `180s` reservations rather than §13.5 lease releases (`0` natural releases in 550 turns).
- **Cross-sponsor dispute deduplication (§14):** Low urgency for 10-sponsor pools given clean `SUPERSEDED` resolution under 5-way concurrent disputes in `06`.
- **Unscheduled E4/E5:** Multi-step `NOVEL` lineage violations (`11` invalid) and honest proposal drop-off after Round 1 persisted as expected.

## Running the Active Patch Regression Suites

```bash
.venv/bin/ruff check tests/v02 tests/v021 tests/v023 tests/test_observability_api.py
.venv/bin/ruff format --check tests/v02 tests/v021 tests/v023 tests/test_observability_api.py
.venv/bin/python -m pytest tests/v02/ tests/v021/ tests/v023/ tests/test_observability_api.py
```

See [server-and-service.md](server-and-service.md#verification-test-suites) for the full offline and black-box HTTP conformance commands.
