---
name: implementation-round
description: >-
  Execute a disciplined 5-step TDD implementation round for an AVGRS feature,
  patch, or plan section: lock down ambiguities, write tests and establish a
  red baseline, deploy subagents to implement the features, verify all tests
  and checks pass, and append a decision log entry to
  AVGRS-Client-Server-Architecture-Plan.md. Use when the user asks to run an
  implementation round or implement a scoped batch of planned changes.
---

# Implementation Round Procedure

Execute each implementation round in strict order. Do not skip the red baseline
or start implementation before ambiguities are locked down.

> **Critical Guardrail — `src/avgrs/core/` Changes:** Any change to
> `src/avgrs/core/` **must be explicitly surfaced** to the user — never make
> silent or incidental edits to `core/`. **If no change to `src/avgrs/core/` was
> approved in Step 1, never touch `src/avgrs/core/` — even if you discover a bug
> or broken behavior there.** Stop, leave `core/` untouched, and surface the
> issue rather than fixing it. Always verify with
> `git diff --stat -- src/avgrs/core/` in Step 4 and call out core impact
> prominently in both the final reply and the Step 5 decision log.

## Step 1 · Lock Down Ambiguities (Read-Only)

1. Read the target section in `AVGRS-Client-Server-Architecture-Plan.md` and
   inspect the affected modules under `src/avgrs/` and `tests/` (read-only).
2. Identify only **high-leverage anchoring decisions** whose outcomes lock in
   downstream details, such as:
   - Wire contracts, schema fields, error codes, and HTTP status codes.
   - Service/layer boundaries — **flag any proposed change to `src/avgrs/core/`
     explicitly** with the exact files, reason, and whether it can stay in
     `protocol/`, `service/`, or `server/` instead.
   - Edge cases, default values, backward-compatibility, and deferred items.
3. Present concrete options with brief examples (use `ask_question` when
   multiple-choice helps) and list anything explicitly out of scope.
4. **Stop and wait for explicit user approval** before editing any files
   (per `AGENTS.md` Discussion-First Default).

---

## Step 2 · Create Tests & Establish Red Baseline

1. Write focused tests covering every locked decision and edge case under
   `tests/` matching repo layout (e.g., `tests/v0*/`, `tests/service/`,
   `tests/test_*.py`).
2. Run the newly added tests:
   ```bash
   .venv/bin/python -m pytest <new-test-paths>
   ```
3. **Validate the red baseline:** Confirm every new test fails for the expected
   behavioral reason (missing feature, wrong status code, unmet invariant) — not
   due to syntax errors, bad imports, or broken test fixtures.
4. Record the red baseline count and failure summary before starting Step 3.

---

## Step 3 · Deploy Subagents to Implement the Features

1. Partition the implementation into **disjoint file/module slices** (e.g.,
   `src/avgrs/protocol/`, `src/avgrs/service/`, `src/avgrs/server/`,
   `src/avgrs/client/`, `web/`) so parallel subagents never edit the same file.
2. Invoke subagents with `invoke_subagent`, giving each a clear, self-contained
   brief that includes:
   - The locked decisions from Step 1 (and explicit non-goals).
   - The exact files/modules it owns (and an **absolute prohibition** on
     touching `src/avgrs/core/` unless pre-approved in Step 1 — even if a bug or
     broken behavior is found there, it must stop, leave `core/` untouched, and
     report back instead of fixing it).
   - The failing tests from Step 2 it should satisfy.
   - Repo quality rules (`ruff` strict type annotations, no `Any`, no
     unrelated edits).
3. Wait for subagent completion notifications (do not poll in a loop).
4. Review returned summaries and resolve any cross-slice integration issues.

---

## Step 4 · Ensure All Tests & Checks Pass

1. Run the round's tests first to confirm red → green, then run linting and the
   full suite:
   ```bash
   .venv/bin/ruff check src tests scripts
   .venv/bin/python -m pytest
   git diff --stat -- src/avgrs/core/
   ```
2. **Surface any `src/avgrs/core/` diff prominently:** If `git diff --stat -- src/avgrs/core/`
   is non-empty, report the exact changed files and why each change was needed
   in your response to the user (even if pre-approved in Step 1). If unplanned,
   treat it as a blocker and ask before keeping it.
3. If wire contracts or versions changed:
   - Regenerate `src/avgrs/protocol/openapi.json` (and any derived schemas).
   - Verify version constants match across `src/avgrs/protocol/schemas.py`,
     `src/avgrs/protocol/openapi.json`, `pyproject.toml`, and
     `web/package.json` when performing a version bump.
4. Fix any regressions outside `src/avgrs/core/` and re-run until green. If a
   failure originates in an unapproved `src/avgrs/core/` bug, **do not fix it** —
   leave `core/` untouched and surface it to the user. Never weaken a new test
   to hide an implementation gap; if an existing test reflects a superseded
   contract, update it and note why in Step 5.

---

## Step 5 · Append Decision Log to `AVGRS-Client-Server-Architecture-Plan.md`

1. Append a dated entry under the relevant patch section in root
   `AVGRS-Client-Server-Architecture-Plan.md` (creating a `#### Decision Log`
   subsection if one does not yet exist). Do not rewrite prior entries.
2. Include in the appended entry:
   - **Date & round scope** (e.g., `2026-12-27 — Round N: <short title>`).
   - **Locked decisions & rationale** (including trade-offs, edge cases, and
     anything explicitly deferred).
   - **Core impact:** Explicitly state `None` or list every modified file in
     `src/avgrs/core/` with rationale and approval reference.
   - **Verification summary** (red baseline failures → green pass counts and
     ruff status).
   - **Files touched / commit(s)** (plus any note on updated legacy tests or
     OpenAPI/version updates).
3. If committing a multi-file round, follow `AGENTS.md` §2 Conventional Commits
   in atomic single-type commits. **Never** run `git push` unless explicitly
   instructed.

---

## Quick Checklist

- [ ] Step 1: High-leverage ambiguities locked down and approved by the user.
- [ ] Step 2: New tests written and red baseline confirmed for the right reasons.
- [ ] Step 3: Implementation delegated to subagents across non-overlapping slices.
- [ ] Step 4: `ruff check`, full `pytest` suite, and `git diff --stat -- src/avgrs/core/` verified (any `core/` change surfaced prominently; OpenAPI/versions synced if applicable).
- [ ] Step 5: Decision log appended to `AVGRS-Client-Server-Architecture-Plan.md` (with explicit `Core impact` line).
