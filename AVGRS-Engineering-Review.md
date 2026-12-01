# AVGRS engineering review

1 December 2026 · Local working tree, including uncommitted changes

Keep the shared workflow and the host-side benchmark. The most important change is to make every reported gain traceable to the exact code that ran and confirm it on data the swarm has never used to choose candidates.

## What I would change first

**Implementation update.** Items 1 and 3 are implemented in the working tree. The findings below describe the behavior observed during the original review. [Current benchmark and report behavior](README.md#benchmark-and-report-behavior)

| Priority | Finding | Recommended change |
| --- | --- | --- |
| 1 | **The GPU can evaluate different code from the code the verifier approved.** The workflow commits and reviews a diff. The ticket records that commit, but the daemon mounts the current working directory containing the candidate. An edit while the ticket waits can put a valid-looking score against the wrong revision. [Verifier](avgrs_workspace/tools/research_batch.py#L348) · [Ticket](avgrs_workspace/tools/submit_benchmark.py#L163) · [GPU mount](hidden_benchmark/daemon.py#L235) | Save the verifier decision against the commit and benchmark its archived source tree, including helper modules. Test that editing the worktree after submission leaves the evaluated source identical. |
| 2 | **The official test data is part of the search loop.** Each tier evaluates on its dataset’s test split. Those scores then steer subsequent proposals. A winning score alone cannot establish that the gain generalizes. [CIFAR-10 split](hidden_benchmark/tiers/tier2_split_cifar10.py#L28) · [Seed selection](avgrs_workspace/tools/selector.py#L182) | Use a validation split for the swarm. Freeze each finalist, then compare it with the baseline on untouched test data across the same recorded random seeds. Report the paired differences and their spread. |
| 3 | **The operator and swarm can pick different winners.** In a two-row fixture, the HTML report headlined tier 1 at 0.80 while the selector chose tier 2 at 0.40. Neither row had dataset provenance. Older completed rows can therefore steer new experiments despite the documented need for a rerun. [Report](avgrs_workspace/tools/report.py#L427) · [Selector](avgrs_workspace/tools/selector.py#L132) · [Existing test](tests/test_selector.py#L70) | Share one rule for which results qualify. Rank verified, completed real-data runs within each tier, label the tier in the headline, and leave older results visible as unverified until rerun. |
| 4 | **Deferred experiments can miss synthesis.** A timeout preserves the worktree, but the next batch schedules only newly registered IDs. A result that arrives late can sit in SQLite without a writeup or cleanup. [Timeout](avgrs_workspace/tools/research_batch.py#L381) · [Next batch](avgrs_workspace/tools/research_batch.py#L542) | Give both entry points a resume operation keyed by experiment ID. Test that resuming twice after a late result produces one writeup, one set of literature entries, and one cleanup. |

## Engineering worth keeping

- **One workflow for two agent systems.** Antigravity and Codex adapt their role calls to the same batch engine. A verifier or lifecycle fix has one implementation, and either entry point benefits. [Antigravity adapter](avgrs_workspace/tools/batch_workflow.py#L14) · [Codex adapter](avgrs_workspace/tools/codex_workflow.py#L307)
- **An experiment and its lineage are recorded together.** A SQLite transaction writes the proposal, parent edges, and literature links together. A failed link cannot leave a half-registered proposal for the next researcher to discover. [Registration transaction](avgrs_workspace/tools/db_cli.py#L212)
- **Failure states remain distinguishable.** New synthetic runs retain diagnostic metrics while contributing no research score. The live dashboard can still report the daemon heartbeat when SQLite is unreadable and shows the queue count as unknown. Both behaviors have targeted tests. [Score projection](tests/test_benchmark_daemon.py#L40) · [Dashboard failure test](tests/test_dashboard.py#L71)

**Verification.** 28 targeted tests passed across seed selection, daemon score handling, data provenance, metrics, worker hooks, and the dashboard. I reproduced the ranking discrepancy in an isolated SQLite database. The asynchronous workflow tests stalled during Windows event-loop initialization, before the test logic ran. Live agents and real GPU runs remain unverified.
