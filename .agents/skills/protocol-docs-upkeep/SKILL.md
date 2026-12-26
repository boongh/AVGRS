---
name: protocol-docs-upkeep
description: >-
  Run automated or on-demand daily upkeep for `docs/protocol/`: check watched
  code, plan, and swarm-lab changes since the sync cursor in
  `docs/protocol/CHANGELOG.md`, verify OpenAPI and version invariants, update
  `active-patch.md`, `planned.md`, `CHANGELOG.md`, `README.md`, and affected
  reference docs strictly under `docs/protocol/`, and create a scoped local
  commit without pushing.
---

# Protocol Docs Upkeep Skill

Follow the canonical upkeep contract in [`docs/protocol/UPKEEP.md`](../../../docs/protocol/UPKEEP.md) step by step.

## Quick Guardrails

1. **Read the canonical contract first:** Always open `docs/protocol/UPKEEP.md` before making changes so any updated rules, watched paths, or file mappings are respected.
2. **Strict write boundary:** Modify files **only** under `docs/protocol/**`. Never edit `src/`, `tests/`, `docs/archive/`, root `README.md`, or `AVGRS-Client-Server-Architecture-Plan.md` (report drift in root docs as warnings instead).
3. **Dirty-docs & no-op guards:**
   - Abort as `BLOCKED_DIRTY_DOCS` if `git status --short -- docs/protocol/` is non-empty before starting.
   - Exit as `NO_OP` with zero edits and zero commits if no watched paths changed since `<!-- last-reviewed-commit: ... -->` in `docs/protocol/CHANGELOG.md` and all code/OpenAPI/version invariants already match.
4. **Code-verified truth only:** Run the read-only Python invariant check in `docs/protocol/UPKEEP.md` §3 and inspect changed source, plan, and lab-log files directly. Never fabricate implementation or lab-verification status.
5. **Scoped commit, never push:** Validate relative links, stage **only** `docs/protocol/` (`git add docs/protocol/` — never `git add -A`), commit as `docs(protocol): daily sync (<short-sha>)`, and **never** run `git push`.
6. **Output format:** End with the exact `Daily Protocol Docs Upkeep Report` block specified in `docs/protocol/UPKEEP.md` §6.
