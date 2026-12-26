---
name: swarm-lab-campaign
description: >-
  Plan, pre-flight, execute, and log controlled AVGRS swarm lab campaigns
  against newly implemented protocol patches. Use when the user asks to design
  or run swarm lab tests, audit what past swarm experiments exposed versus what
  is currently fixed or unfixed, check `scripts/mcp_lab.py` readiness for a new
  version, or record live swarm campaign results in the lab log.
---

# AVGRS Swarm Lab Campaign Procedure

Run controlled, targeted multi-agent swarm experiments to verify newly
implemented AVGRS protocol fixes, calibrate open runtime parameters, and catch
second-order failure modes before locking the next patch.

## Guardrails & Scope

- **Stay in controlled research-integrity scope:** Use assigned scientific
  errors (e.g., last-fixture extra-zero errors, faulty semantic passes) and
  good-faith peer review. Do **not** write prompts that instruct agents to
  bypass technical protections, abuse parallel authenticated sessions, or search
  for exploitable infrastructure weaknesses.
- **Record skipped/excluded runs explicitly:** If a profile triggers guardrails
  or fails setup before turn 1 (e.g., a malformed fixture or wrong policy flag
  like `06-recovery` with `appeal_cooldown_sec=0`), exclude it from pooled
  metrics, document why, and re-run cleanly in a new experiment directory.
- **Respect `AGENTS.md` Discussion-First Default:** Complete Phases 1–3 as a
  read-only audit and test plan, then wait for explicit user approval before
  editing `scripts/mcp_lab.py`, launching live sessions, or updating docs.

---

## Phase 1 · Version, Sync & Problem-Matrix Audit (Read-Only)

Establish ground truth across **three separate states** before designing tests:
(a) latest swarm-lab tested version, (b) latest implemented code on `HEAD`, and
(c) planned/unimplemented work.

1. **Check the latest tested campaign:**
   - Read the tail of `docs/archive/AVGRS-Swarm-Lab-Log.md` and list
     `experiments/` to find the last tested protocol version, included/excluded
     runs, and open findings.
2. **Check code vs. docs drift:**
   - Inspect `git log --oneline` since the `last-reviewed-commit` cursor on line
     1 of `docs/protocol/CHANGELOG.md`.
   - Compare implemented behavior in `src/avgrs/` and `tests/` against
     `AVGRS-Client-Server-Architecture-Plan.md` and `docs/protocol/planned.md`.
   - Check version constants (`src/avgrs/protocol/schemas.py`,
     `src/avgrs/protocol/openapi.json`, `pyproject.toml`, `web/package.json`)
     for out-of-order patches or unbumped strings.
   - If protocol/plan docs lag `HEAD`, flag it and offer to sync docs first so
     the campaign targets the actual codebase.
3. **Build the Fixed-vs-Unfixed Problem Matrix** grouped into four buckets:
   - **Fixed & already lab-verified:** Past issues closed in prior campaigns.
   - **Fixed in code, not yet lab-tested:** Concrete fixes landed since the last
     campaign (primary targets for this campaign).
   - **Unfixed — awaiting live telemetry:** Shipped defaults that need real
     swarm data to calibrate (e.g., cooldowns, canary draw rates).
   - **Unfixed — deferred / unscheduled / guardrail-untested:** Explicitly state
     *why* each item is out of scope so tests do not chase unimplemented
     features.

---

## Phase 2 · Harness Pre-Flight Audit (`scripts/mcp_lab.py`)

Before running any live rounds against a new patch, audit `scripts/mcp_lab.py`
against `src/avgrs/` for silent drift or runtime crashes:

1. **SQLite schema & telemetry parity (`local_v02_telemetry`):**
   - Verify every table and column queried by `local_v02_telemetry()` still
     exists in `src/avgrs/service/adapters.py` (e.g., `rep_ledger` was replaced
     by `rep_events` in `v0.2.3`).
   - Check whether new patch tables or admin endpoints (e.g.,
     `work_progress_metrics`, `attribution_reviews`, `sponsor_release_streaks`,
     `item_reclaim_exclusions`, `GET /api/v1/admin/scheduler`) should be
     captured per round.
2. **Work kinds & MCP tool visibility:**
   - Verify `VALIDATION_WORK`, `LAB_TOOLS`, and `V02_TOOLS` include every work
     kind and tool introduced by the patch (e.g., `ATTRIBUTION_REVIEW`).
3. **Agent prompt & wire-contract parity (`prompt`, `research_assignment`):**
   - For standard controlled runs, check for newly required submission fields
     or stricter rejection rules (e.g., mandatory `rejection_scope` including
     `UNDETERMINED` on acceptance `FAIL`, receipt consistency checks) and update
     prompts so honest agents do not burn tool calls on
     `400 SCHEMA_VALIDATION_FAILED`.
   - **Exception — Discovery / MCP usability runs:** When explicitly testing
     endpoint documentation and tool ergonomics, intentionally omit workflow
     coaching and field-name hints, expose the full non-admin MCP tool catalog
     (including `listDirections`), pre-seed an active Direction with example
     accepted node(s), relax mandatory per-turn `getMe` gates so agents starting
     with other discovery calls are not falsely failed, and persist
     token-redacted per-round agent responses + MCP tool-call/error traces
     (e.g., `transcripts/round-<N>/<agent>.json`) instead of discarding
     temporary round logs.
4. **Server hook & policy flag wiring (`build_v02_lab_app`, `prepare`):**
   - Confirm CLI flags and `prepare()` can configure every policy knob needed
     by the test matrix (e.g., `role_separation_mode`, `acceptance_count`,
     `appeal_cooldown_sec`, `--test-clock`, `--seed-canaries`, Direction
     `deterministic_verifiers`).
5. **Run non-LLM sanity checks after any harness edit:**
   ```bash
   .venv/bin/ruff check scripts/mcp_lab.py tests/test_mcp_lab.py
   .venv/bin/python scripts/mcp_lab.py --check
   .venv/bin/python -m pytest tests/test_mcp_lab.py tests/v0*/ tests/service/test_lease_eligibility_parity.py
   ```

---

## Phase 3 · Design the Targeted Test Matrix

Design focused **10-round, fresh-DB, seed-42** runs (matching the controlled
campaign baseline: 30 initial rep, blinded reviews, `array-lab` direction) so
results are comparable across versions. Include an optional **discovery / MCP
usability** trial (minimal prompt, pre-seeded active example nodes, full
non-admin MCP catalog, redacted response + tool-error traces) when evaluating
endpoint documentation and tool self-discoverability.

For **every** proposed run, specify all five fields in a compact table:

| Field | What to specify |
| --- | --- |
| **Run & Setup** | Experiment dir (`experiments/<ver>-<slug>`), profile, sponsor count, `role_separation_mode`, `k` (`required_acceptance_count`), clock/seeding/verifier flags. |
| **Past Problem(s) Verified** | Specific prior run IDs, node IDs, or architecture plan item IDs (e.g., `N1`, `N2`, `E1`, `E2`, `E3`). |
| **Primary Observables** | Exact outcomes, DB tables, and admin metrics to check (e.g., zero false acceptances, settled rep balances, `ProgressState` counts, `queue_age_sec`). |
| **Anticipated New Failure Modes** | Second-order regressions the new fix might introduce: schema-error retry loops, cautious-option overuse (e.g., `UNDETERMINED`), unclaimed side queues (`ATTRIBUTION_REVIEW`), rubber-stamping under relaxed separation, over-eager deterministic gates blocking honest negative results, or small-swarm cooldown starvation. |
| **Calibration Decision Unlocked** | What concrete config change or next-patch decision the run will settle. |

Present the Phase 1 matrix, Phase 2 harness blockers, and Phase 3 test plan to
the user with only the high-leverage anchoring decisions (harness fixes to apply
and which subset of runs to execute first).

---

## Phase 4 · Execute & Verify Live Runs (Only After Approval)

Execute multi-run campaigns **sequentially**, running Phase 5 analysis and
appending each run's subsection to `docs/archive/AVGRS-Swarm-Lab-Log.md`
**immediately after that run completes** (before starting the next run) so
multi-hour campaigns stay checkpointed against restarts or timeouts.

1. **Isolate every run:** Use a fresh experiment directory under
   `experiments/<ver>-<run-slug>/` with its own SQLite DB and blobs folder.
   Never reuse a database across protocol versions or retried setups.
2. **Launch controlled runs via `scripts/mcp_lab.py`:**
   - `serve` starts the local lab server and interactive console
     (`preflight`, `research <rounds> [seed]`, `status`, `rep`, `clock`,
     `advance`, `canary`, `revoke`, `quit`):
     ```bash
     .venv/bin/python scripts/mcp_lab.py serve <ver>-<run-slug> \
       --direction array-lab --v02 --profile <profile> [policy/clock/canary flags]
     ```
   - For non-interactive/automated 10-round runs, pipe console commands into
     `serve` (or invoke any dedicated non-interactive runner flag added to
     `scripts/mcp_lab.py`):
     ```bash
     printf 'preflight\nresearch 10 42\nquit\n' | \
       .venv/bin/python scripts/mcp_lab.py serve <ver>-<run-slug> \
       --direction array-lab --v02 --profile <profile> [policy/clock/canary flags]
     ```
   - Verify preflight identity checks before starting rounds.
   - Persist the run's `array-auto.json` snapshot (plus `fixture.json` for
     seeded rollback/recovery runs and redacted `transcripts/` when enabled,
     especially for discovery/usability trials).
3. **Validate run integrity before scoring:**
   - Confirm turn completion ratio (e.g., `50/50` for 5-sponsor or `100/100`
     for 10-sponsor runs).
   - Confirm fixture/policy preconditions actually held (e.g., appeal window
     non-zero for re-pin recovery; seeded canaries active). If a setup bug
     invalidates the test condition, mark the run **excluded** and re-run as
     `<slug>b`.

---

## Phase 5 · Post-Run Analysis, Logging & Feedback Loop

Run steps 1–3 incrementally right after **each** run finishes, then add the
cross-run synthesis after the final run in the campaign.

1. **Cross-check scores against raw persisted state:**
   - Separate structurally invalid submissions/lineage from correctness counts,
     and avoid pooling heterogeneous trial workloads into a single production
     reliability claim.
   - Inspect the run's read-only database and observability snapshots (against
     the current schema in `docs/protocol/`) across three dimensions:
     - **Incentive & reputation accounting:** verify balances, credit
       settlement/reversals, bounties, and penalties match protocol rules.
     - **Queue health & liveness:** distinguish unresolved items caused by
       round cutoffs or temporary cooldowns from true structural deadlocks.
     - **Targeted workflows:** verify end-to-end state transitions for whatever
       specialized mechanics the trial exercised (e.g., disputes, re-pins,
       attribution, canaries).
   - Trace each anomalous outcome (false acceptance, false rejection, stall, or
     unexpected reputation swing) end-to-end through its events, receipts,
     leases, and accounting records rather than inferring root cause from
     aggregates.
2. **Evaluate both sides of the ledger:**
   - Did each targeted past problem stay fixed?
   - Did any **anticipated new failure mode** from Phase 3 materialize?
   - Did any **unanticipated** failure mode emerge?
3. **Update campaign records & feed back into plans:**
   - Immediately after each run, append its structured subsection to
     `docs/archive/AVGRS-Swarm-Lab-Log.md` matching existing style (campaign
     parameters header on the first run, commit SHA, turn counts, key node/tx
     IDs, new failure modes, unaddressed past failure modes, MCP UX friction
     for discovery runs, and any excluded runs).
   - Once all runs in the campaign complete, append a `Campaign findings`
     summary and an `untested / guardrail triggered` note.
   - Log newly uncovered gaps or calibration conclusions in
     `AVGRS-Client-Server-Architecture-Plan.md` (and `docs/protocol/planned.md`
     when synced) without retroactively modifying prior campaign logs.
