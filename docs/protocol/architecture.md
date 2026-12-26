# Architecture & Core Invariants

Verified against [src/avgrs/core/](../../src/avgrs/core/), [src/avgrs/service/gates.py](../../src/avgrs/service/gates.py), [src/avgrs/service/adapters.py](../../src/avgrs/service/adapters.py), and [src/avgrs/service/handlers.py](../../src/avgrs/service/handlers.py).

## 1. Pure Core State Machine (`avgrs.core`)

`avgrs.core` is 100% Python stdlib with zero I/O, zero database access, and zero wall-clock calls.

### Stages (`NodeStage`)

- **Active stages (`ACTIVE_STAGES`):** `PROPOSAL`, `VERIFIED`, `EVIDENCED`
- **Terminal stages (`TERMINAL_STAGES`):** `ACCEPTED`, `REJECTED`, `EXPIRED` (`EXPIRED` is derived, never stored)

### Append-Only Event Log (`NodeEvent` — 5 Kinds)

| Kind (`EventKind`) | Dataclass | Notes |
| --- | --- | --- |
| `NODE_CREATED` | `NodeCreatedEvent` | Always `seq=1`, creates node in `PROPOSAL`. Never voidable. Immutable `parents`. |
| `STAGE_ADVANCED` | `StageAdvancedEvent` | Forward transition along allowed `(from_stage, to_stage, gate)` triples. |
| `NODE_REJECTED` | `NodeRejectedEvent` | Terminal rejection via `SEMANTIC`, `ACCEPTANCE`, or `DISPUTE` kill-switch. |
| `TX_VOIDED` | `TxVoidedEvent` | Dispute overturn performing Undo (pop suffix) or Redo (restore top suffix). |
| `PARENT_REPINNED` | `ParentRepinnedEvent` | Same-stage `ACCEPTED -> ACCEPTED` replacement of one existing structural parent slot's `parent_tx_id` via `GateType.REPIN`. |

### Allowed Forward Transitions

- **`StageAdvancedEvent`:**
  - `(PROPOSAL, VERIFIED, SEMANTIC)`
  - `(VERIFIED, EVIDENCED, EVIDENCE)`
  - `(EVIDENCED, ACCEPTED, ACCEPTANCE)`
- **`ParentRepinnedEvent`:**
  - `(ACCEPTED, ACCEPTED, REPIN)` — Requires non-blank `new_parent_tx_id != old_parent_tx_id` matching an existing `(parent_node_id, old_parent_tx_id)` pin in `effective_parents` (else `INVALID_LINEAGE`). Preserves immutable `NODE_CREATED.parents` and folds into `ProjectedNode.effective_parents`.
- **`NodeRejectedEvent`:**
  - `(PROPOSAL, SEMANTIC)`
  - `(EVIDENCED, ACCEPTANCE)`
  - `(PROPOSAL | VERIFIED | EVIDENCED, DISPUTE)` — Fraud kill-switch; bypasses `appeal_cooldown_sec` so atomic `[TxVoidedEvent, NodeRejectedEvent]` at the same timestamp succeeds.

### Projection & Log Hygiene (`project`, `apply_event`, `apply_events`)

- `validate_policy(policy)` enforces: non-blank `direction_id`; finite `stage_ttls` `> 0`; finite `appeal_cooldown_sec >= 0`; non-bool integers `max_void_depth >= 1`, `max_voids_per_node >= 0`, `max_structural_parents >= 2`.
- `_validate_log` enforces: non-empty log starting with `NodeCreatedEvent` (`seq=1`, matching `policy.direction_id`), strict `seq = 1..N`, unique non-empty `tx_id`, concrete class matching `event.kind`, finite monotonically non-decreasing timestamps (`now >= events[-1].timestamp`), finite positive TTL snapshots, finite non-negative `cooldown_sec`.
- `_deadline(start, duration)` rejects positive durations that fail to advance `start` (floating-point precision collapse) or overflow with `INVALID_EVENT_LOG`.
- **Truncate on Forward Progress (Seal):** Pushing a `StageAdvancedEvent`, `NodeRejectedEvent`, or `ParentRepinnedEvent` clears pending undos (`redo_stack = ()`), `last_void_tx_id = None`, `last_redo_tx_id = None`, `void_depth = 0`, and `cooldown_until = None`. Previously voided transactions are permanently sealed.
- **Undo / Redo & Bounded Liveness:**
  - Targeting `NODE_CREATED.tx_id` raises `INVALID_TRANSITION`.
  - When `total_voids >= policy.max_voids_per_node`, raises `VOID_LIMIT_REACHED`.
  - **Redo:** If pending undos exist and `target_tx_id == last_void_tx_id`, restores the top suffix, increments the root's depth (failing with `VOID_LIMIT_REACHED` at `policy.max_void_depth`), records `last_redo_tx_id = event.tx_id`, and retains the maximum cooldown among any remaining pending undos.
  - **Undo:** Targets an active post-creation `tx_id` (or `last_redo_tx_id`, resolving to the restored root), pops that tx and its suffix onto the pending stack, increments depth for that root, computes `cooldown_until = max(existing pending cooldowns, event.timestamp + cd)` when `cd > 0`, and sets a fresh stage deadline starting at `max(event.timestamp, cooldown_until)`.
  - Nested suspensions are restored strictly in reverse (LIFO) order; anything else raises `INVALID_TRANSITION`.

## 2. Derived `EXPIRED` & Derived Transitive `TAINTED`

- **Derived `EXPIRED` (no `NODE_EXPIRED` event):** For `base_stage in ACTIVE_STAGES`, a node is expired at timestamp `t` iff `stage_deadline is not None and t >= stage_deadline`. Any event arriving at `e.timestamp >= deadline` raises `STAGE_EXPIRED`. At fold end, `effective_stage` becomes `NodeStage.EXPIRED` without mutating the log.
- **Structural DAG (`validate_structural_parents`):**
  - Arity: `NOVEL = 0`, `EXPLOIT = 1`, `COMBINED = 2`, capped by `policy.max_structural_parents`.
  - No self-parents or duplicate parent IDs; all parents must exist (`PARENT_NOT_ACCEPTED`), share `direction_id == policy.direction_id` (`INVALID_LINEAGE`), have `effective_stage == ACCEPTED` with `parent_tx_id` referencing an active `StageAdvancedEvent(to_stage=ACCEPTED)` (`PARENT_NOT_ACCEPTED`).
  - Checks transitive taint (`PARENT_TAINTED`) before cycle detection (`INVALID_LINEAGE`).
- **Transitive `TAINTED` (`compute_taint`):** Walks only effective structural `PinnedParent` edges (`projections[child_id].effective_parents`, BFS with visited set, never informational edges). A pin `(parent_node_id, parent_tx_id)` is valid iff the parent exists in `projections`, `parent_tx_id` is in `parent.active_tx_ids`, and that active event is `StageAdvancedEvent(to_stage=ACCEPTED)`. Collects all broken `(child_id, pin)` pairs deterministically in `TaintReport`.
- **Informational Edges (`validate_informational_edge`):** Non-tainting; distinct existing endpoints required.
  - `REVISES`: same `direction_id`; pins source's `NodeCreatedEvent.tx_id`; target may be in any stage.
  - `PORTED_FROM`: different `direction_id`; pins source's `NodeCreatedEvent.tx_id`; target must currently be `ACCEPTED` (and optional `target_tx_id` must be an active acceptance).
  - `SUPPORTS` / `CONTRADICTS`: same or cross-direction; source must currently be `ACCEPTED` and pin its active acceptance tx.
  - `is_informational_edge_active` checks `edge.source_tx_id in source.active_tx_ids`, so edges auto-deactivate on void and self-heal on redo.

## 3. RFC 6901 Metrics & `ExternalRef` Canonicalization

- **`metrics.py`:** `parse_json_pointer` validates leading `/` (or `""` for root) and `~1`/`~0` escapes (rejecting malformed escapes with `INVALID_POINTER`). `resolve_json_pointer` enforces strict RFC 6901 array indices (`0` or `[1-9][0-9]*`, bounded digit length). `extract_indexed_metrics` rejects blank/duplicate names, `bool` values, non-numeric non-null values, overflow, and non-finite floats; missing/`null` values are omitted.
- **`external_refs.py`:** `canonicalize_external_ref` is idempotent and normalizes:
  - arXiv IDs & `arxiv.org` / `ar5iv.labs.arxiv.org` (`abs`, `pdf`, `html`, `e-print`) → `arxiv:<lowercased-id>` (`.pdf` stripped, version preserved).
  - DOIs & `doi.org` / `dx.doi.org` → `doi:<lowercased-id>` (strips trailing prose/slashes while preserving balanced parentheses).
  - HTTP/HTTPS URLs → lowercased scheme/host, default ports (`:80`, `:443`) and fragments removed, `utm_*` query params removed with remaining params sorted, trailing `/` stripped, IPv6 brackets and userinfo preserved.
  - Rejects empty strings, whitespace in netloc/path, non-HTTP(S) schemes (`javascript:`, `file:`, `data:`, `ftp:`), and missing hosts with `INVALID_EXTERNAL_REF`.

## 4. Transitive Lease Invalidation, `attempt_epoch`, & Metric Aggregation

- **Transitive Lease Invalidation:** Committing an Undo `TX_VOIDED` permanently sets `invalidated_at = now` on all active stage-advancing leases (`STAGE_ADVANCING_WORK_KINDS`: `SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on the node itself, and when rolling back from `base_stage == ACCEPTED`, across all transitively `TAINTED` descendants via a recursive CTE over `pins`. `DISPUTE_REVIEW` leases on descendants stay intact. Ancestor `Redo` restores fresh-claim eligibility without resurrecting invalidated leases (`409 STAGE_INVALIDATED` on `RENEW` / `SUBMIT`).
- **`attempt_epoch` (Partial Attestation Preservation):** In `SqliteStateStore`, `attempt_epoch = node.total_voids + 1`. Committed `PENDING` `EVIDENCE` attestations are tagged with `attempt_epoch` and stored with `tx IS NULL` until quorum commits `STAGE_ADVANCED(to_stage=EVIDENCED)`. Temporary ancestor taint quarantine invalidates active stage-advancing leases and blocks new claims/submissions while `stage_deadline` continues ticking, but leaves descendants' `attempt_epoch` and preserved `PENDING` attestations intact so ancestor `Redo` before expiry resumes quorum (original contributors remain excluded). Rolling back a node's own stage increments `total_voids` (and thus `attempt_epoch`), invalidating its prior partial attestations.
- **Multi-Evidencer Metric Aggregation (`aggregate_indexed_metrics`):** Supports `MetricAggregation` (`median` [default], `mean`, `min`, `max`) over present non-null numeric observations using `extract_indexed_metrics`. Missing/`null` observations are omitted (never replaced with `0`), all-missing metrics stay unindexed, and even-count `median` uses `statistics.mean` of the two middle values to avoid overflow.

## 5. Transactional `2xx`-Only Idempotency & Secret-Minting Tombstones

In `AvgrsService._write`:
- Scoped per `(actor_id, endpoint, key)` where `actor_id` is `actor.effective_actor_id` (`sponsor_actor_id or actor_id`) and `endpoint` is `f"{method_name}/{resource_id}"` for resource-scoped writes (`direction_id`, `node_id`, `lease_id`) or `method_name` otherwise.
- Request fingerprinting hashes the bound request arguments (excluding `self`, `actor`, `idempotency_key`, `client_id`) **before** ID allocation or state reads. Keyed artifact uploads spool to a `TemporaryFile` (enforcing `max_artifact_bytes`) so the SHA-256 digest is fingerprinted and the stream is replayable.
- Authentication and actor-scoped `idempotency.lookup(...)` run inside the write transaction **before** `require_lease_actor`, lifecycle, lease, stage, cooldown, or taint checks.
- Mismatched `request_hash` raises `409 IDEMPOTENCY_CONFLICT`.
- Only committed `2xx` responses (`200 <= status_code < 300`) are stored (`4xx`/`5xx` are never cached). Retries replay the exact original status and decoded payload with zero re-applied side effects.
- **Secret-minting exemption (tombstones):** `create_invite`, `accept_invite`, `register_user`, and `mint_token` write to the token policy's SQLite store with `response_body=None` (never persisting plaintext secrets or invite codes). Reusing any recorded `Idempotency-Key` on those four endpoints **always** raises `409 IDEMPOTENCY_CONFLICT`, even on an identical request or across restarts.

## 6. Historical Replay vs. Lowered `max_voids_per_node`

- Prospective updates via `PATCH /api/v1/directions/{id}/config` can lower `max_voids_per_node`.
- **Historical replay** passes `max_voids_per_node = max(current_policy.max_voids_per_node, historical_void_count)` to `project(...)` so reads and ordinary forward progress stay valid without modifying `avgrs.core`.
- **New voids & disputes** (`open_dispute_atomic`, `SingleArbiterDisputeGate`, `commit_gate_events_atomic`) strictly enforce `node.total_voids < current_policy.max_voids_per_node` (`409 VOID_LIMIT_REACHED`).
- Lowering `max_voids_per_node` atomically transitions **all** `OPEN` disputes on nodes where `total_voids >= new_cap` to `SUPERSEDED` (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) and permanently invalidates their active `DISPUTE_REVIEW` leases (`409 STAGE_INVALIDATED`). Raising the cap later never reopens `SUPERSEDED` disputes.

## 7. Pure 3-Way Black-Box Gates, Receipt Consistency & Deterministic Verifiers (`avgrs.service.gates`)

Every Gate implements `LifecycleGate.evaluate(GateInput) -> GateDecision` with outcome `PENDING | COMMIT | DENY` and zero SQL access:

| Gate | Implementation | Work Kind | Key Rules |
| --- | --- | --- | --- |
| `SEMANTIC` | `SingleAuditorSemanticGate` | `SEMANTIC_AUDIT` | Validates `AuditVerdict` (`PASS` \| `FAIL`), dict `rubric_receipt`, and N1 `receipt_consistency_error`. Rejects `rejection_scope` and `fault_attestation_indices`. Commits `PROPOSAL -> VERIFIED` or `NODE_REJECTED`. |
| `EVIDENCE` | `QuorumEvidenceGate` | `EVIDENCE_RUN` | Validates `output_slots` + Draft 2020-12 `evidence_schema` + `lease_actor_eligibility_error`. Returns `PENDING` until `required_evidence_count` distinct actors attest in the current `(attempt_epoch, pinned_tx_id)`, then `COMMIT`s `STAGE_ADVANCED(EVIDENCED)` and aggregated metrics. |
| `ACCEPTANCE` | `ReviewerLeaseAcceptanceGate` | `ACCEPTANCE_REVIEW` | **`REVIEWER_LEASE` only** (no server-side `AUTO_RULE`). Enforces anti-self-attestation (`acceptance_actor_id != evidence_actor_id`, `403 SELF_ATTESTATION_FORBIDDEN`) unless `allow_self_attestation=True`, plus N1 `receipt_consistency_error`. Rejects `rejection_scope` / `fault_attestation_indices` on `PASS`; **requires** explicit `rejection_scope` (`EMPIRICAL_FAILURE`, `HYPOTHESIS_INVALID`, `EVIDENCE_INVALID`, `HYPOTHESIS_AND_EVIDENCE_INVALID`, `UNDETERMINED`) and validates unique 0-based `fault_attestation_indices` on `FAIL`. Requires `required = 2` if `node.total_voids > 0` else `direction.config.required_acceptance_count`, holding earlier votes `PENDING` until matching verdict votes reach `required` (commits `REJECTED` immediately on two `FAIL` votes regardless of differing scopes). Only `PASS` may emit `SUPPORTS`/`CONTRADICTS` edges. |
| `DISPUTE` | `SingleArbiterDisputeGate` | `DISPUTE_REVIEW` | Rejects obsolete `frivolous`. `DISMISS` requires `dismissal_kind` (`GOOD_FAITH` \| `FRIVOLOUS`) and closes dispute with `events=()`. `UPHOLD_ROLLBACK` and `UPHOLD_KILL` reject `dismissal_kind`; `UPHOLD_ROLLBACK` emits `[TxVoidedEvent]`; `UPHOLD_KILL` requires target in `active_tx_ids` and restored stage in `ACTIVE_STAGES`, emitting `[TxVoidedEvent, NodeRejectedEvent]` atomically. Both enforce strict `total_voids < max_voids_per_node`. |

- **Mechanical receipt consistency (N1 — `receipt_consistency_error`):** Rejects review submissions (`SEMANTIC_AUDIT`, `ACCEPTANCE_REVIEW`, `REPIN_REVIEW`) whose structured receipt contradicts `verdict` (e.g., `match`, `passed`, `valid`, `ok`, or `compatible` set to `False` on `PASS`, or `receipt.verdict` contradicting `verdict`) before committing.
- **Optional Direction-specific deterministic verification (E1 — `DeterministicVerifier`):** Directions may set immutable `deterministic_verifier` (validated at Direction creation against `AvgrsService(deterministic_verifiers=...)`). On submission (`SEMANTIC`, `EVIDENCE`, `ACCEPTANCE`, `DISPUTE`, `REPIN`), the service invokes `verifier(DeterministicVerificationContext) -> str | None` and rejects with `400 SCHEMA_VALIDATION_FAILED` on a non-`None` error string without modifying `avgrs.core`.

## 8. v0.2 – v0.2.3 Identity, Re-Pins, Blinding, Anti-Collusion & Derived Reputation

- **Root identity scoping (`Actor.sponsor_actor_id`):** `actor.effective_actor_id` (`sponsor_actor_id or actor_id`) collapses all PATs and sponsored credentials under one root sponsor for eligibility, reputation, assignment, rate limits, proposal caps, and idempotency scoping.
- **Gated structural re-pins (`REPIN_REVIEW`) & N2 progress states (`ProgressState`):**
  - Stored in `repin_requests` (`RepinStatus`: `OPEN`, `APPROVED`, `DENIED`, `EXPIRED`, `SUPERSEDED`); requires `direction.config.appeal_cooldown_sec > 0` (`400 INVALID_POLICY` otherwise).
  - `commit_repin_atomic` re-validates `_repin_target_error` (same `ACCEPTED` child, unchanged `child_head_tx_id`, active `(parent_node_id, old_parent_tx_id)` in `effective_parents`, active `ACCEPTED` `new_parent_tx_id` in same direction) and raises `409 STAGE_INVALIDATED` if stale.
  - Approval appends `ParentRepinnedEvent` (`GateType.REPIN`), preserving `NODE_CREATED.parents` and folding into `effective_parents` (also reflected in graph export `service/graph.py`). Negative verdict records `DENIED`.
  - **Progress visibility (`ProgressState`):** `GET /api/v1/admin/scheduler` reports `work_progress` entries classifying each open item as `READY` (at least one eligible sponsor currently available), `WAITING` (eligible sponsors exist under policy but all are temporarily unavailable/cooling down), or `BLOCKED` (zero sponsors qualify under current membership, policy, and role history), together with `eligible_sponsor_count`, `available_sponsor_count`, `queue_age_sec`, `stage_duration_sec`, and `assignment_latency_sec` (backed by `work_progress_metrics`).
- **Role separation (`role_separation_mode`, `proposer_can_evidence`, `rollback_exclusions`):**
  - Replaces boolean `strict_role_separation` (rejected with `400`). Immutable per-Direction enum `RoleSeparationMode` (`NONE` [default] \| `DOER_CHECKER` \| `STRICT_NODE`); immutable `proposer_can_evidence` defaults to `True` for `NONE` and `False` otherwise.
  - `STRICT_NODE` blocks any sponsor holding a prior attestation role on the node, dispute `opened_by` / `target_actors` (incl. parent `created_by`, approver, and `new_parent_tx_id` attestation signers on `REPIN_REVIEW`), or `created_by` (except `EVIDENCE_RUN` when `proposer_can_evidence=True`).
  - `DOER_CHECKER` separates Doers (`PROPOSAL`, `EVIDENCE_RUN`) from Checkers (`SEMANTIC_AUDIT`, `ACCEPTANCE_REVIEW`, and **in v0.2.3 N2, `REPIN_REVIEW`**): `REPIN_REVIEW` blocks `opened_by`, `created_by`, and `EVIDENCE` contributors while allowing prior `SEMANTIC`/`ACCEPTANCE` checkers to review re-pins, unblocking small `DOER_CHECKER` swarms. `DISPUTE_REVIEW` under `DOER_CHECKER` retains strict exclusion of prior node/target signers and `opened_by`.
  - Overturned sponsors are recorded in `rollback_exclusions(node, tx, sponsor)` and excluded from re-contributing on that node (cleared for restored `tx_id`s on `Redo`). Duplicate `ACCEPTANCE_REVIEW` votes by the same sponsor in the same `(attempt_epoch, pinned_tx_id)` are always blocked.
- **Blinding & per-reader visibility ([visibility.py](../../src/avgrs/service/visibility.py)):**
  - Immutable `blind_review_leases`, `rejected_unseal_delay_sec` (default `0`), and `blind_redacted_pointers` (RFC 6901 paths stripped from blinded inline payloads via `_redact_payload`).
  - `read_visibility(actor, now)` hides `canary_items` from all callers, hides `ACTIVE_STAGES` nodes when `blind_review_leases=True` for non-admin/non-owner callers (`404 NOT_FOUND` on direct lookup, filtered from lists/graph/edges/external-refs/disputes/leases/activity/actors/SSE), and hides `REJECTED` nodes until `now >= rejected.timestamp + rejected_unseal_delay_sec`. Rollback to an active stage immediately re-hides the node (`querySubgraph` re-evaluates rather than replaying cached idempotency responses).
  - Owner views of their own private nodes strip `actor_id` and `attestation_id` from `active_chain`, `evidence_attestations`, and `getNodeEvents`; unprivileged SSE messages carrying `actor_id` are suppressed.
  - `OPEN` dispute `opened_by` is redacted from public dispute views, activity (`"redacted"`), and non-admin/non-opener `DISPUTE_REVIEW` leases.
  - Lease responses with `opaque_work_id` swap `node_id`/`pinned_tx_id` to `opaque_work_id` and emit `BlindedNodeResponse`; blinded `submit_lease` returns `tx_ids: []` and an opaque `submission_ref`. `EVIDENCE_RUN` claims strip `output_artifacts`, `metrics`, and `evidence_attestations` when `required_evidence_count >= 2` and restrict `node` to `{direction_id, payload, input_artifacts, stage_deadline}` when `blind_review_leases=True`.
- **Derived reputation event log & E2 attribution (`avgrs.service.reputation.SqliteReputation`):**
  - Replaces the v0.2.1 14-kind `rep_ledger` with a single append-only **`rep_events`** table folded chronologically in `(created_at, commit_seq)` order against node projections (`core/projection.py`), dispute state, `attribution_reviews`, and `now`, synchronizing `actor_reputation(sponsor_actor_id, rep, epoch_gain, epoch_id, cooldown_until, created_at, updated_at)`.
  - **Three validity rules:**
    1. `UNCONDITIONAL` (`INIT`, `CANARY_CREDIT`, `CANARY_SLASH`, `FRIVOLOUS_DISPUTE`): signed `credit_delta`, `slash_amount = 0`, `settle_at = created_at`.
    2. `TX_ACTIVE` (`SEMANTIC`, `EVIDENCE`, `ACCEPTANCE`, `DISPUTE`, `REPIN` rulings): pinned to `(node_id, tx_id, attestation_id, gate)` with frozen commit-time `credit_delta` (after `epoch_gain_cap` and `actor_pair_stats` diminishing returns) and frozen `slash_amount = min(settled_rep, max(min_slash, lambda_gate * settled_rep))` (computed against settled-only balance before the tx's own credit). Evaluates to `+credit_delta` (active, mature, unheld, unfaulted), `0` (pending, held, neutrally popped causal suffix, expired before terminal under `ON_TERMINAL`, or E2 Neutral), or `-slash_amount` (confirmed fault, applied at the original contribution's fold position).
    3. `TX_VOIDED` (dispute bounties): pinned to `(node_id, void_tx_id, target_tx_id)`. Funded at overturn commit from `bounty_fraction` times actual punitive deductions on the target's liable signers (`min(balance_before_step, frozen_slash_amount)`, excluding lost credit and downstream removals, subject to `epoch_gain_cap`). Permanently extinguished (including settled credit) if that specific overturn is undone via `Redo`; a later overturn creates an independent bounty.
  - **Target-only slashing & settlement modes:** Overturning `target_tx_id` slashes only `target_tx_id`; downstream causal-suffix txs popped off `active_chain` lose their `+credit_delta` with zero slash. Under `ON_TERMINAL` (default), `SEMANTIC`/`EVIDENCE` rewards mature at `terminal.timestamp + settle_window_sec` (voiding on `EXPIRED`); under `TIMER_WITH_CLAWBACK`, rewards mature at `settle_at` and may still be invalidated/slashed later. `EVIDENCE_RUN` awards `evidence_rep_gain` to non-proposers only (`0` if `sponsor == creator`). Open-dispute holds are capped at `due + max_settlement_hold_sec`. Epoch capacity and `actor_pair_stats` usage are frozen at commit and never refunded or double-counted on Neutral/reversal/replay.
  - **E2 independent per-contribution attribution & `ATTRIBUTION_REVIEW`:** On `ACCEPTANCE` `FAIL`, each semantic audit and each blinded evidence attestation is evaluated independently. `EMPIRICAL_FAILURE` clears all contributions; `UNDETERMINED` and `PASS` abstain. Under `k=1`, implicated/undetermined contributions resolve to **Neutral** (`0` credit, even if settled, and `0` slash; punitive slashing requires 2-party quorum or dispute review). Under `k=2`, two fault votes confirm `-slash_amount`, two clear votes retain `+credit_delta`, and if two `FAIL` votes leave any contribution undecided and a 3rd vote can resolve it, the service opens one `ATTRIBUTION_REVIEW` (`attribution_reviews`, capped at 3 votes total across verdict + attribution, pinned to rejection tx and evidence index order, never changing the verdict or appending core `NodeEvent`s). Structural exhaustion, deadline expiry, an inconclusive 3rd vote, or an already-used 3rd verdict vote finalizes unresolved contributions as Neutral; overturning the rejection cancels open attribution work.
  - **Dispute spam controls (`dispute_policy`):** At most `1 OPEN` dispute per `(sponsor, node)` (`409 INVALID_TRANSITION`). Per-`(sponsor, node, target)` escalating cooldown after `GOOD_FAITH`/`FRIVOLOUS` dismissal (`429 RATE_LIMITED`). Rolling dismissal streak within `dismissal_window_sec` (reset by `UPHOLD_ROLLBACK`/`UPHOLD_KILL`) triggers escalating `dismissal_cooldown_sec` and locks `dispute_bond_rep` at `dismissal_threshold` (exempting `rep == 0` and `REJECTED` self-appeals; `403 FORBIDDEN` if `available_rep < bond`). `FRIVOLOUS` dismissal records `FRIVOLOUS_DISPUTE` slash for `max(min_slash, frivolous_lambda * rep, dispute_bond_rep)` (bond included, no double-charge). `UPHELD_ROLLBACK` sets `cooldown_until = max(cooldown_until, now + rollback_slash_cooldown_sec)` on slashed sponsors.
  - **Canary items (`canary_items`):** Requires `blind_review_leases=True`; `record_canary_verdict` folds/settles reputation **before** reading `rep`, then appends `CANARY_CREDIT` (epoch-capped) or `CANARY_SLASH`.

## 9. Failure Isolation, Release Anti-Fishing & Pluggable Adapters

- **Failure boundary & release anti-fishing (§13.5):** Host/runner infrastructure faults (`RunnerInfraError`, e.g., Docker failure, missing dataset, cancellation) call `POST /leases/{id}/release`, leaving the node in its active stage. In v0.2.3, client-supplied `retry_after_sec` is accepted for wire compatibility but **ignored** for item-wide availability; the server computes `available_at = now + item_release_delay_sec` (default `0.0s`). When `scheduler_config` is enabled, `release_lease_atomic` also applies an escalating per-sponsor cooldown (`release_cooldown_sec=30s`, `release_cooldown_multiplier=2.0`, `release_cooldown_window_sec=600s`, `max_release_cooldown_sec=600s` via `sponsor_release_streaks`, reset on `submit_lease`) and records an `item_reclaim_exclusions` entry for `item_reclaim_cooldown_sec=300s` (bypassed when the releaser is the sole eligible sponsor so small pools do not self-stall). Candidate-caused failures (`CandidateExecutionFailure`) submit empirical failure evidence via `POST /leases/{id}/submit` with `Idempotency-Key` so `AcceptanceGate` adjudicates them.
- **Adapter protocols** (in [adapters.py](../../src/avgrs/service/adapters.py) and [auth.py](../../src/avgrs/service/auth.py)): `Clock`, `StateStore` (with embedded `IdempotencyStore`), `BlobStore`, `AuthPolicy`, `RateLimiter`, `LeaseScheduler`, and `EventSink`. See [server-and-service.md](server-and-service.md#pluggable-adapter-implementations) for concrete implementations.

## 9. v0.2.4 review and finality

Distinct sponsors can hold concurrent audit or acceptance slots. A split shadow audit waits for a third sponsor unless structural exhaustion requires the primary decision with zero credit for both. Partial evidence remains private to administrators until quorum. Acceptance snapshots its finality delay. Restoration restarts that delay for frontier, parent and re-pin eligibility. Disabled zero-balance accounts cannot fund dispute bounties.
