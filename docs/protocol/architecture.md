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

## 7. Pure 3-Way Black-Box Gates (`avgrs.service.gates`)

Every Gate implements `LifecycleGate.evaluate(GateInput) -> GateDecision` with outcome `PENDING | COMMIT | DENY` and zero SQL access:

| Gate | Implementation | Work Kind | Key Rules |
| --- | --- | --- | --- |
| `SEMANTIC` | `SingleAuditorSemanticGate` | `SEMANTIC_AUDIT` | Validates `AuditVerdict` (`PASS` \| `FAIL`) + dict `rubric_receipt`. Commits `PROPOSAL -> VERIFIED` or `NODE_REJECTED`. |
| `EVIDENCE` | `QuorumEvidenceGate` | `EVIDENCE_RUN` | Validates `output_slots` + Draft 2020-12 `evidence_schema` + `lease_actor_eligibility_error`. Returns `PENDING` until `required_evidence_count` distinct actors attest in the current `(attempt_epoch, pinned_tx_id)`, then `COMMIT`s `STAGE_ADVANCED(EVIDENCED)` and aggregated metrics. |
| `ACCEPTANCE` | `ReviewerLeaseAcceptanceGate` | `ACCEPTANCE_REVIEW` | **`REVIEWER_LEASE` only** (no server-side `AUTO_RULE`). Enforces anti-self-attestation (`acceptance_actor_id != evidence_actor_id`, `403 SELF_ATTESTATION_FORBIDDEN`) unless `allow_self_attestation=True`. Only `PASS` may emit `SUPPORTS`/`CONTRADICTS` edges. |
| `DISPUTE` | `SingleArbiterDisputeGate` | `DISPUTE_REVIEW` | `DISMISS` (accepts optional boolean `frivolous=False`) closes dispute with `events=()`. `UPHOLD_ROLLBACK` emits `[TxVoidedEvent]`. `UPHOLD_KILL` requires target in `active_tx_ids` and restored stage in `ACTIVE_STAGES`, emitting `[TxVoidedEvent, NodeRejectedEvent]` atomically. Both enforce strict `total_voids < max_voids_per_node`. |

## 8. v0.2 Identity, Re-Pins, Blinding, Anti-Collusion & Reputation

- **Root identity scoping (`Actor.sponsor_actor_id`):** `actor.effective_actor_id` (`sponsor_actor_id or actor_id`) collapses all PATs and sponsored credentials under one root sponsor for eligibility, reputation, assignment, rate limits, proposal caps, and idempotency scoping.
- **Gated structural re-pins (`REPIN_REVIEW`):**
  - Stored in `repin_requests` (`RepinStatus`: `OPEN`, `APPROVED`, `DENIED`, `EXPIRED`, `SUPERSEDED`); requires `direction.config.appeal_cooldown_sec > 0` (`400 INVALID_POLICY` otherwise).
  - `commit_repin_atomic` re-validates `_repin_target_error` (same `ACCEPTED` child, unchanged `child_head_tx_id`, active `(parent_node_id, old_parent_tx_id)` in `effective_parents`, active `ACCEPTED` `new_parent_tx_id` in same direction) and raises `409 STAGE_INVALIDATED` if stale.
  - Approval appends `ParentRepinnedEvent` (`GateType.REPIN`), preserving `NODE_CREATED.parents` and folding into `effective_parents` (also reflected in graph export `service/graph.py`). Negative verdict records `DENIED`.
- **Strict role separation (`strict_role_separation`):** Immutable per-Direction flag. When enabled, `ACCEPTANCE_REVIEW` excludes the prior `SEMANTIC` auditor in addition to `created_by` and `EVIDENCE` contributors; `REPIN_REVIEW` excludes `requested_by`, parent `created_by`, and the actor who approved `new_parent_tx_id` (checked on `effective_actor_id`).
- **Blinded review leases (`blind_review_leases`):** Immutable per-Direction flag. Lease responses swap `node_id` and `pinned_tx_id` to `opaque_work_id` (from `work_assignments`) and emit a `BlindedNodeResponse` containing only `node_id` (opaque), `direction_id`, `payload`, `input_artifacts`, `output_artifacts`, `metrics`, `disputes`, `stage_deadline`, and stripped `evidence_attestations` (`evidence_payload`, `output_artifacts`, `receipt`). Lookups on `GET /nodes/{opaque_work_id}` and `/events` return `404`.
- **Append-only reputation ledger (`avgrs.service.reputation.SqliteReputation`):**
  - Materialized `actor_reputation(sponsor_actor_id, rep, epoch_gain, epoch_id, cooldown_until, created_at, updated_at)` updated in the same SQL write transaction as `rep_ledger` (`UNIQUE(kind, ref_event_id)`).
  - **8 ledger event kinds:** `INIT`, `CREDIT_PENDING`, `CREDIT_SETTLED`, `SLASH`, `RESTORE`, `CANARY_CREDIT`, `CANARY_SLASH`, `FRIVOLOUS_DISPUTE_SLASH`.
  - **Lazy settlement & dispute hold:** `_settle_reputation` resets tumbling epochs (`floor(now / epoch_duration_sec)`), skips `tx_id`s targeted by `OPEN` disputes (or currently being overturned), checks `tx_id in projected.active_tx_ids`, and caps credited gains by `epoch_gain_cap`.
  - **Pair diminishing returns:** `actor_pair_stats` scales `CREDIT_PENDING` delta as `base_rep_gain / pair_count` per sorted `(sponsor_a, sponsor_b)` pair within the current epoch.
  - **Overturn slashing, restore & double-slash guard:** `_reputation_overturn` skips already-unrestored `SLASH` rows for `(tx_id, attestation_id)`, slashes `max(min_slash, lambda * rep)` (`semantic_slash_lambda` for `SEMANTIC`, `acceptance_slash_lambda` otherwise) floored at `0.0` via `actual_slashed = min(rep, amount)`, and appends `RESTORE` refunding `actual_slashed` on `Redo` (referenced by `ref_event_id`).
  - **Frivolous dispute slash:** `DISMISS` with `frivolous: true` records `FRIVOLOUS_DISPUTE_SLASH` for `frivolous_dispute_slash` against `dispute.opened_by`; good-faith `DISMISS` (`frivolous: false`) incurs zero slash.
  - **Canary items (`canary_items`):** Requires `blind_review_leases=True`; `record_canary_verdict` issues `CANARY_CREDIT` (epoch-capped) or `CANARY_SLASH`.

## 9. Failure Isolation & Pluggable Adapters

- **Failure boundary:** Host/runner infrastructure faults (`RunnerInfraError`, e.g., Docker failure, missing dataset, cancellation) call `POST /leases/{id}/release` with optional `retry_after_sec` backoff (capped at `AssignmentSchedulerConfig.max_release_backoff_sec` when configured), leaving the node in its active stage. Candidate-caused failures (`CandidateExecutionFailure`) submit empirical failure evidence via `POST /leases/{id}/submit` with `Idempotency-Key` so `AcceptanceGate` adjudicates them.
- **Adapter protocols** (in [adapters.py](../../src/avgrs/service/adapters.py) and [auth.py](../../src/avgrs/service/auth.py)): `Clock`, `StateStore` (with embedded `IdempotencyStore`), `BlobStore`, `AuthPolicy`, `RateLimiter`, `LeaseScheduler`, and `EventSink`. See [server-and-service.md](server-and-service.md#pluggable-adapter-implementations) for concrete implementations.
