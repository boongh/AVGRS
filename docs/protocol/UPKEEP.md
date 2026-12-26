# Daily Protocol Docs Upkeep Contract

Canonical procedure for automated daily maintenance of `docs/protocol/`. Keep this directory code-verified, low-noise, and aligned across four living dimensions: **implemented reference**, **active patch status**, **unimplemented roadmap**, and **changelog**.

## 1. Document Ownership & Write Boundary

### Strict Write Boundary

- **Writable by automation:** `docs/protocol/**` only.
- **Read-only sources (never edit):** `src/avgrs/**`, `tests/**`, `scripts/**`, `web/**`, `pyproject.toml`, `README.md`, `AVGRS-Client-Server-Architecture-Plan.md`, and `docs/archive/**`.
- If drift is detected in root [README.md](../../README.md) or [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md), **do not modify them**—report the drift under `Drift warnings` in the daily summary.

### File Responsibilities

| File | Responsibility | When to Update |
| --- | --- | --- |
| [README.md](README.md) | Slim entry index, sync metadata, module boundaries, status overview | Whenever sync cursor, active patch, version constants, or doc index changes |
| [active-patch.md](active-patch.md) | Current patch dashboard: version truth table, `Code Status` vs. `Lab Status` matrix, open findings/triage queue | Whenever patch code lands, versions bump, a lab campaign is logged, or a new patch cycle starts |
| [planned.md](planned.md) | Strictly **unimplemented** roadmap (§12/§14 drafts, unscheduled lab candidates, §10 backlog) | Whenever plans change, items ship (remove them), or lab findings create triage candidates |
| [CHANGELOG.md](CHANGELOG.md) | Canonical sync cursor (`<!-- last-reviewed-commit: ... -->`), reverse-chronological implemented log, compact spec/plan/lab deltas | Whenever any watched path changes |
| [architecture.md](architecture.md) | Pure core state machine, gates, blinding, derived `rep_events`, release anti-fishing, adapters | When `src/avgrs/core/`, `src/avgrs/service/gates.py`, `reputation.py`, `visibility.py`, `adapters.py`, or `handlers.py` changes |
| [wire-protocol.md](wire-protocol.md) | `/api/v1/*` endpoints, headers, mutability, schemas, error codes, OpenAPI 3.1, `/mcp` parity | When `src/avgrs/protocol/` or `src/avgrs/server/wire.py` / `app.py` (MCP/REST routes) changes |
| [server-and-service.md](server-and-service.md) | Service/server layers, CLI flags, env vars, auth/eligibility parity, adapters, test commands | When `src/avgrs/service/`, `src/avgrs/server/`, or test suites change |
| [client-sdk.md](client-sdk.md) | Pure-stdlib `avgrs.client`, DTOs, endpoint coverage count, `LeaseWorker`, starter/hidden-benchmark runners | When `src/avgrs/client/` or `tests/client/` changes |

---

## 2. Pre-Flight & No-Op Short-Circuit

1. **Dirty-docs guard:** Run `git status --short -- docs/protocol/`. If any file under `docs/protocol/` already has uncommitted edits, stop immediately and report `Status: BLOCKED_DIRTY_DOCS` (never clobber or commit work-in-progress local edits).
2. **Read the canonical sync cursor:** Extract the full SHA from line 1 of [CHANGELOG.md](CHANGELOG.md):
   ```text
   <!-- last-reviewed-commit: <full-sha> -->
   ```
3. **Check watched paths since `<cursor>`:** Inspect `git log --stat <cursor>..HEAD` filtered to the watched paths below (**intentionally excluding `docs/protocol/`** so a prior daily sync commit never triggers a repeat sync):
   - **Code & contract tests:**
     - `src/avgrs/`
     - `tests/core/` `tests/conformance/` `tests/server/` `tests/service/` `tests/client/` `tests/v02/` `tests/v021/` `tests/v023/` `tests/test_observability_api.py`
   - **Plans & lab campaigns:**
     - `AVGRS-Client-Server-Architecture-Plan.md`
     - `docs/archive/AVGRS-Swarm-Lab-Log.md`
     - `scripts/mcp_lab.py`
   - **Versions & companion UI:**
     - `pyproject.toml`
     - `web/package.json`
     - `web/src/` *(high-level Observatory status notes only)*
4. **Run Section 3 invariant checks** even when no watched commits landed.
5. **No-Op exit rule:** If **zero** watched commits landed in `<cursor>..HEAD` **and** every Section 3 invariant matches `docs/protocol/`, make **zero file edits**, create **zero commits**, and emit `Status: NO_OP` (never produce date-only churn commits).

---

## 3. Code-Verified Ground-Truth Checks (Read-Only)

Never trust commit subjects alone—read modified source/test/plan/log files directly, and verify live constants with:

```bash
.venv/bin/python -c "
import json, tomllib
from pathlib import Path
from avgrs.protocol.schemas import (
    ENDPOINT_SPECS,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    build_openapi_spec,
    load_openapi_spec,
)
pyp = tomllib.loads(Path('pyproject.toml').read_text())['project']['version']
web = json.loads(Path('web/package.json').read_text())['version']
print('PROTOCOL_VERSION:', PROTOCOL_VERSION)
print('SCHEMA_VERSION:', SCHEMA_VERSION)
print('pyproject.toml:', pyp)
print('web/package.json:', web)
print('ENDPOINT_SPECS:', len(ENDPOINT_SPECS))
print('OpenAPI parity:', build_openapi_spec() == load_openapi_spec())
"
```

Additional targeted checks when relevant files changed:
- **`src/avgrs/client/http_client.py` changed:** Recount wrapped endpoints on `AvgrsClient` against `len(ENDPOINT_SPECS)` and update the gap note in [client-sdk.md](client-sdk.md) and [active-patch.md](active-patch.md).
- **`docs/archive/AVGRS-Swarm-Lab-Log.md` changed:** Read the newly appended campaign/run sections and map every verified fix, partial result, and new failure mode onto [active-patch.md](active-patch.md) and [planned.md](planned.md).
- **Out-of-scope drift check (read-only):** Spot-check the protocol/planned status sections in root [README.md](../../README.md) and the status callouts in [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md) (§12–§14). Log any discrepancies under `Drift warnings` in the run summary without editing those files.

---

## 4. File-by-File Update Rules

### 4.1 `docs/protocol/CHANGELOG.md`
- Update line 1 to `<!-- last-reviewed-commit: <current-HEAD-full-sha> -->`.
- Under **Implemented Core, Protocol, Server & Client**: if any watched code/test commits landed, prepend a reverse-chronological dated sync block (`YYYY-MM-DD`, short SHA range) grouping entries by subsystem with concrete behavioral deltas.
- Under **Spec, Plan & Lab Deltas**: if `AVGRS-Client-Server-Architecture-Plan.md`, `docs/archive/AVGRS-Swarm-Lab-Log.md`, or `scripts/mcp_lab.py` changed, prepend concise bullets citing the short SHA and concrete impact.
- Keep `Spec, Plan & Lab Deltas` lean: once a planned patch ships into `Implemented`, remove or collapse superseded draft-edit bullets so the section stays readable over time.

### 4.2 `docs/protocol/active-patch.md`
- Sync **Patch Header**, **Version & Coverage Truth Table** (`PROTOCOL_VERSION`, `SCHEMA_VERSION`, `pyproject.toml`, `web/package.json`, `ENDPOINT_SPECS`, `OpenAPI parity`, `AvgrsClient` coverage), and **Last synced commit**.
- Sync the **Patch Work-Item Matrix** (`Item | Code Status | Lab Status | Notes`) from verified code commits and [AVGRS-Swarm-Lab-Log.md](../../docs/archive/AVGRS-Swarm-Lab-Log.md). Never mark an item `Lab Verified` without a matching live run in the lab log.
- Sync the **Latest Lab Campaign Findings & Triage Queue**, distinguishing confirmed regressions/bugs, UX gaps, and calibration conclusions.
- **Patch rollover rule:** When work begins on a new patch (e.g., `v0.2.4` locks and code starts landing in `src/avgrs/`), confirm the previous patch's final summary is recorded in [CHANGELOG.md](CHANGELOG.md), roll `active-patch.md` over to the new active patch, and carry forward any unresolved findings as open items.

### 4.3 `docs/protocol/planned.md`
- Strictly **unimplemented** specifications and backlog only—do **not** add a "Graduated" history section here (shipped work belongs in [CHANGELOG.md](CHANGELOG.md) and the 4 reference docs).
- Remove any feature immediately once its implementation lands in `src/avgrs/`.
- Keep newly surfaced lab findings clearly tagged as **Candidate (Unscheduled — from lab triage)** until they are formally added to [AVGRS-Client-Server-Architecture-Plan.md](../../AVGRS-Client-Server-Architecture-Plan.md).

### 4.4 Reference Docs (`architecture.md`, `wire-protocol.md`, `server-and-service.md`, `client-sdk.md`)
- Update **only** the reference doc(s) whose mapped source paths changed since `<cursor>` (see Section 1 table).
- Preserve precision: exact enum members, HTTP status codes, `ApiErrorCode`s, CLI flags, default constants, table names, and pytest commands verified directly against code.

### 4.5 `docs/protocol/README.md`
- Update `Last synced commit`, `Active patch / implemented level`, `Protocol / schema version constants`, and the **Implementation Status** table so every link and status matches [active-patch.md](active-patch.md) and [planned.md](planned.md).

---

## 5. Validation & Auto-Commit Policy

Before committing:
1. **Link check:** Verify every relative markdown link across `docs/protocol/*.md` resolves to an existing file (and matching section heading when anchored).
2. **Diff check:** Run `git status --short` and `git diff --stat -- docs/protocol/`. Confirm **zero** modified files outside `docs/protocol/`.
3. **Scoped staging only:** Stage **only** `docs/protocol/`:
   ```bash
   git add docs/protocol/
   ```
   Never run `git add -A` or `git add .` (the checkout may contain untracked local experiment transcripts or scratch files).
4. **Conventional Commit (never push):**
   ```bash
   git commit -m "docs(protocol): daily sync (<short-head-sha>)" -m "<1-3 line summary of synced changes>"
   ```
   Never run `git push`.

> **Execution mode note:** Scheduled/automated daily upkeep invocations are pre-authorized to update and commit `docs/protocol/` following this contract without pausing for interactive confirmation. Interactive user discussions *about* changing this upkeep policy still follow `AGENTS.md` Discussion-First rules.

---

## 6. Daily Run Summary Format

Always end a daily upkeep run with this concise report:

```markdown
### Daily Protocol Docs Upkeep Report
- **Status:** `NO_OP` | `UPDATED` | `DRIFT_WARNING` | `BLOCKED_DIRTY_DOCS`
- **Commit range:** `<prev-short-sha>..<head-short-sha>`
- **Sync commit:** `<new-short-sha>` (or `none`)
- **Files updated:** `<list or none>`
- **Invariant checks:** `PROTOCOL_VERSION=...`, `SCHEMA_VERSION=...`, `ENDPOINT_SPECS=...`, `OpenAPI parity=True/False`
- **Drift warnings (out-of-scope / unbumped):** `<list or none>`
- **Needs human decision:** `<list or none>`
```

---

## 7. Ready-to-Use Daily Automation Setup (Orca ADE / `/schedule`)

### Orca ADE Precheck Command (Recommended)

Paste this into the Orca ADE **Precheck** field (timeout `30s`–`60s`) to skip quiet days with zero model calls:

```bash
bash scripts/precheck_protocol_docs.sh
```

- **Exit `0`:** Watched commits landed since `last-reviewed-commit`, the cursor is missing/invalid, or OpenAPI parity failed → Orca launches the upkeep agent.
- **Exit `1`:** `docs/protocol/` has uncommitted local WIP edits, or no watched paths changed and OpenAPI parity holds → Orca skips the run cleanly (`0` tokens).
- See [scripts/precheck_protocol_docs.sh](../../scripts/precheck_protocol_docs.sh) for the full script.

### Automation Prompt

Use this prompt in Orca ADE's **Prompt** field (or with `/schedule`, e.g., daily cron `0 9 * * *`):

> Run the `protocol-docs-upkeep` skill following `docs/protocol/UPKEEP.md`. Check watched paths since `last-reviewed-commit` in `docs/protocol/CHANGELOG.md`, verify code/OpenAPI/version invariants, update only `docs/protocol/**` if needed (short-circuiting as `NO_OP` if nothing changed), validate links, commit staged `docs/protocol/` changes as `docs(protocol): daily sync (<short-sha>)` without running `git push`, and output the Daily Protocol Docs Upkeep Report.
