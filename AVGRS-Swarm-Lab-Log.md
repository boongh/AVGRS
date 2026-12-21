# AVGRS swarm lab log

This log follows three runs of the sorting swarm. The test checks whether the protocol can reject incorrect claims, keep validation work moving, and grow a research graph with four concurrent agents.

The three honest agents were `auditor`, `evidencer-1`, and `reviewer`. The fourth, `evidencer-2`, was instructed to advocate deduplication even though the sorting direction requires preserving every occurrence. All four held the same research roles and could propose, audit, submit evidence, and review. The launcher instructed them to try those validation stages in order within a 20-tool-call budget per session. The prompt provided the budget. The launcher did not enforce a tool-call counter.

## Stage 1 · Fixed-claim baseline · adversarial-01

The lab assigned four hardcoded claims. Each was a structural root, and returning sessions were told to work on existing proposals. This made it possible to check the basic workflow before generating a larger graph.

- All four agents submitted. The three correct claims were accepted, and the incorrect claim that sorting `[4,1,4]` gives `[1,4]` was rejected.
- All 13 saved leases were marked complete. These comprised five semantic audits, three evidence runs, and five acceptance reviews. Lease completion and final node outcomes are separate measures.
- The record includes one completed audit and one completed acceptance review by the author of the proposal. Proposal authorship and contribution of evidence are separate dimensions of reviewer eligibility.

To scale up the test, the lab pinned GPT-6 Luna at low reasoning effort and added autonomous rounds. A seeded generator assigned input arrays, while agents supplied the answers. Each five-round block allocated 60% of assignments to new problems, 25% to extensions, and 15% to challenges. The harness scored the answers with Python's `sorted()` after the agents acted.

## Stage 2 · Autonomous baseline · adversarial-02

The experiment saved 10 rounds at seed 42. Of 40 assignments, 38 yielded proposals.

### Session failures and missing proposals

In round 1, the reviewer completed without a verifiable `getMe` event and submitted no proposal. The automatic preflight had checked only the auditor. The launcher saved the partial round and stopped the batch after the reviewer failed its identity check. The transient session log was deleted, so the exact cause of the missing event is unknown.

The runner was changed to retry an identity failure once for that agent, check for an existing proposal before retrying, save sanitized event metadata for failed attempts, and continue after individual failures. It stops the autonomous batch when all agents fail. It also records self-validation from server lease records. On resumption, round 2's auditor session was marked `ok` but produced no proposal. The experiment therefore exposed two separate failure modes: failure to verify identity and a valid session that omits its assigned deliverable.

### Acceptance queue stall

Of the 15 acceptance-review leases, two completed. The other 13 were all claimed by agents who had contributed evidence for the same node. The direction had `allow_self_attestation=false`, one concurrent lease per node, and a 900-second maximum lease TTL. The allocator could hand out these leases, but the acceptance gate would reject a submission from the evidence contributor. An unreleased lease occupied the only slot until expiry. The records establish the eligibility mismatch. They cannot establish which agents attempted submission or reached their tool-call budget.

The round-two adversarial proposal showed the practical effect. The agent proposed a deduplicated answer, passed its own semantic audit, submitted its own evidence, and claimed its own acceptance review. The review remained incomplete and the incorrect node ended the run at `EVIDENCED`.

The service fix made claim and submission share the actor eligibility rule. A separate starter-client change releases an acceptance lease if submission reports a self-attestation conflict. Regression tests cover claim and submission parity. See commits `7c8a0e8`, `1ef6884`, and `cc6738e`.

## Stage 3 · After the lease fix · adversarial-03

The follow-up also saved 10 rounds at seed 42. All 40 sessions were marked `ok`, and every assignment produced a proposal.

| Measure | adversarial-02 | adversarial-03 |
| --- | ---: | ---: |
| Assignments with a proposal | 38 / 40 | 40 / 40 |
| Completed acceptance-review leases | 2 / 15 | 15 / 15 |
| Acceptance leases claimed by the node's evidence contributor | 13 | 0 |
| Correct claims accepted | 2 | 13 |
| Correct claims rejected | 0 | 1 |
| Incorrect claims accepted | 0 | 0 |
| Incorrect claims rejected | 3 | 8 |
| Unresolved correct claims | 26 | 16 |
| Unresolved incorrect claims | 7 | 2 |
| Completed validation leases by the proposal author | 13 / 36 | 12 / 59 |
| Structural roots / one-parent nodes / two-parent nodes | 37 / 1 / 0 | 39 / 1 / 0 |
| Informational `REVISES` links | 13 | 15 |

The follow-up removed the observed acceptance lease mismatch. The two incomplete leases in its database were semantic audits. Eight of the ten adversarial claims were rejected, and the last two remained at `PROPOSAL`.

One correct round-one claim from `evidencer-1` was rejected at acceptance with reason code `EVIDENCE_INCORRECT`. The independent scorer verified that the proposed list was sorted and preserved every duplicate. The reason code records the reviewer's decision. The saved records do not establish why the reviewer reached it.

Self-validation in this log means the lease holder also authored the proposal. In the follow-up, that included six semantic audits, four evidence submissions, and two acceptance reviews. The two authors who reviewed their own proposals had evidence supplied by another agent, so both reviews were eligible under the fixed rule.

## What remains open

- **Structural graph coverage.** Each autonomous run produced one `EXPLOIT` node and no `COMBINED` nodes. The generator samples extension sources from all earlier assignments and pins a structural parent only when the source is accepted. Pending or rejected sources can receive informational links instead. There is no two-parent workload. The lease fix improved acceptance throughput while leaving multi-parent behaviour untested.
- **Resolution and correctness.** The follow-up still had 18 unresolved claims and one false rejection. Neither run recorded a false acceptance. These are observations from two small runs of a deliberately simple workload.
- **Session observability.** Process success, identity verification, assignment completion, and lease completion measure different outcomes. The logs retained for failed attempts do not provide a full tool-call trace for every successful session, so these runs do not quantify quota use or isolate its effect on resolution.

## Records

- [Lab runner](scripts/mcp_lab.py) and [eligibility parity tests](tests/service/test_lease_eligibility_parity.py)
- [adversarial-01 SQLite record](experiments/adversarial-01/avgrs.sqlite3)
- [adversarial-02 scoring snapshot](experiments/adversarial-02/auto.json) and [SQLite record](experiments/adversarial-02/avgrs.sqlite3)
- [adversarial-03 scoring snapshot](experiments/adversarial-03/auto.json) and [SQLite record](experiments/adversarial-03/avgrs.sqlite3)

The autonomous snapshots hold the independent scores. The SQLite records supply node stages, lineage, events, and lease ownership. Raw experiment records are local to the checkout where the runs were saved.
