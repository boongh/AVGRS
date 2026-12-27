# AVGRS Client/Server Split & Field-Agnostic Protocol Plan

> **Planning Status:** All Stages (1–5) finalized. Ready for TDD Milestone M1-T when instructed to implement.
> **Diagrams:** [AVGRS-State-Transitions.mmd](./AVGRS-State-Transitions.mmd) · [AVGRS-Graph-Topology.mmd](./AVGRS-Graph-Topology.mmd) · [AVGRS-Client-Server-Leases.mmd](./AVGRS-Client-Server-Leases.mmd)

---

## 0. Long-Term Vision & Design Principles

AVGRS is evolving from a single-host, file-queue continual-learning harness (`avgrs_workspace/`) into a **two-split distributed system across a REST API boundary**:

1. **AVGRS Server (Authoritative Core):** Domain-blind coordinator managing Research Directions, the experiment/citation DAG, deterministic schema & topology validation, event-sourced node lifecycles, pull-based work leases, content-addressed artifact blobs, and deterministic graph synthesis.
2. **Lightweight Client Harnesses:** Thin clients pointed at an AVGRS server so contributors can donate LLM quotas (Proposal authors, Semantic Auditors, on-demand prose synthesizers) and/or execution compute (automated benchmark/proof runners, or human wet-lab interfaces).
3. **Public Research Hub (Eventual Goal):** Publicly hosted AVGRS server where anyone can propose a Research Direction (schemas, rubric, runner profile) subject to approval, opening it to community/agent participation.

### Abstraction Boundary (Invariants First, Trust Mechanics Parked)
All human/LLM/committee judgment is isolated behind four black-box **Gate** interfaces:
- `Semantic Gate` — evaluates Proposal fidelity against the Direction's verification rubric.
- `Evidence Gate` — evaluates sufficiency of submitted empirical artifacts.
- `Acceptance Gate` — final commit decision into the canonical Direction graph.
- `Dispute Gate` — adjudicates challenges targeting prior transition transactions (`tx_id`).

Reputation weighting, quorum floors, committee sampling, slashing, Sybil resistance, appeal bonds, and compute hosting economics are deferred to [Section 10.2](#102-trust-mechanics-anti-spam--public-hub-economics) until the core protocol, invariants, and REST contract are locked down.

### Global Invariants
1. **Immutability:** Node payloads (hypotheses, rubric receipts, artifact hashes) never mutate in place. Revisions create a new `PROPOSAL` (optionally linked via `REVISES`).
2. **Direction Isolation:** Structural parent edges (`NOVEL`: 0, `EXPLOIT`: 1, `COMBINED`: 2 distinct in-direction parents) form a strict DAG confined to one Direction.
3. **Strict Stage Isolation (Oracle Property):** Each stage treats the previous stage's guarantee as a trusted precondition.
4. **Bounded Liveness:** Every node terminates in finite time (`ACCEPTED`, `REJECTED`, or `EXPIRED`).
5. **Strictly Linear Node History:** A node's active state only moves forward or backward along a single linear chain — never branches into competing futures.
6. **Claim/Submit Actor Eligibility Parity:** For any `(actor, work_kind, direction, work_item, pinned_tx_id)` snapshot, the set of actors eligible to **claim** a lease MUST equal the set of actors eligible to **submit/finalize** that lease (single predicate enforced at claim time and as defense-in-depth at submit time, with live `AuthPolicy` re-checks after Item 18 idempotency replay; `RELEASE` remains permitted for the lease holder).

---

## Stage 1: Scope, Repo Boundary & Field-Agnostic Execution Contract *(Finalized)*

### 1.1 Repository & Runtime Strategy
- **Greenfield Python Prototype (`src/avgrs/`):** Build the v0.1 server, protocol schemas, and reference client SDK cleanly under `src/avgrs/`. Leave `avgrs_workspace/` untouched as the legacy reference; adapt `hidden_benchmark/` as the first external Evidence Runner client talking strictly over HTTP (zero direct SQLite or filesystem queue access).
- **Prototype Stack:** FastAPI + Uvicorn + SQLite WAL (behind a clean storage repository interface) + `jsonschema` for Direction payload validation.
- **Black-Box HTTP Conformance Suite:** All protocol tests talk exclusively through the HTTP REST API (no internal Python imports or DB inspection).
- **Future Rust v1.0 Binary:** The Python prototype validates ergonomics and protocol semantics; production v1.0 will be a Rust binary verified against the **exact same HTTP black-box test suite**, with formal verification applied to the critical safety paths (`project(events, now)`, transition invariants, DAG acyclicity, Direction isolation, and derived taint).

### 1.2 Self-Contained `PROPOSAL` (Model A)
- Implementation/procedure authoring happens **client-side before submission**.
- A `PROPOSAL` bundles the hypothesis together with its concrete test artifact(s):
  - CS / ML: hypothesis + code bundle / diff artifact
  - Formal math (e.g., Lean 4): conjecture + proof/project bundle
  - Wet-lab / empirical: hypothesis + experimental protocol/procedure document
- This keeps the server 100% free of git worktrees or domain-specific build stages, preserves the 3 active stages (`PROPOSAL → VERIFIED → EVIDENCED`), and upholds the Oracle Property (*once `VERIFIED`, an Evidencer can execute the pinned artifact bundle directly*).

### 1.3 Unifying Code & Non-Code Evidencers (`runner_type` + `media_type` + Artifact Slots)
To let automated runners know *whether* and *how* to execute a node without leaking domain logic into the server:

- **Fixed per Direction (`execution_profile`):**
  - `runner_type`: Open, namespaced string opaque to the server (never a hardcoded server enum).
    - Official defaults: e.g., `avgrs.official/cl-gpu-docker-v2`, `avgrs.official/lean4-lake-v1`, `avgrs.official/manual-protocol-v1`.
    - Community/custom runners: e.g., `org.spinnaker/spynnaker-sim-v1`, `community/verilog-verilator-v1`. Anyone proposing a Direction with a custom runner supplies its schemas, slot definitions, and optional runner repo/container metadata — zero server changes required.
  - `input_slots`: Named artifact slots required/optional on a `PROPOSAL`, each specifying an expected `media_type` (MIME-style string, e.g., `application/gzip`, `text/x-verilog`, `text/markdown`, `application/json`) and size cap (`max_bytes`).
  - `evidence_schema` & `output_slots`: JSON Schema + required/optional output artifact slots submitted to reach `EVIDENCED`.
- **Pull-Based Capability Matching:** Evidencer clients claim leases filtered by the `runner_type`(s) and/or `direction_id`(s) they support. The server checks slot presence, `media_type`, and size caps deterministically without inspecting byte contents.
- **Client UI Display:** UIs may activate specialized renderers for known `runner_type`s (e.g., continual-learning tier plots, Verilog waveforms) and gracefully fall back to generic rendering driven by each slot's `media_type` + Direction JSON Schemas for any unknown `runner_type`.

*(Open experiments and deferred items for Stages 1–5 are consolidated in [Section 10](#10-deferred-work--post-v02-backlog).)*

---

## Stage 2: Event-Sourced State Machine, Disputes & Rollback Semantics *(Finalized)*

See [AVGRS-State-Transitions.mmd](./AVGRS-State-Transitions.mmd).

### 2.1 Minimal Append-Only Event Log (`NodeEvent`)
Each node owns an append-only event log (`seq = 1..N`, globally unique `tx_id`, `timestamp`, `actor_id`) containing **only actor/gate decisions** (no clock-tick events):

1. `NODE_CREATED` — initializes node in `PROPOSAL` with immutable payload hash, `direction_id`, lineage type (`NOVEL | EXPLOIT | COMBINED`), and pinned parents `[(parent_node_id, parent_tx_id)]`. Never voidable.
2. `STAGE_ADVANCED` — `PROPOSAL → VERIFIED` (`Semantic`), `VERIFIED → EVIDENCED` (`Evidence`), or `EVIDENCED → ACCEPTED` (`Acceptance`). Carries `gate_receipt_hash` and `artifact_refs`.
3. `NODE_REJECTED` — `PROPOSAL → REJECTED` (`Semantic`), `EVIDENCED → REJECTED` (`Acceptance`), or `ACTIVE_STAGE → REJECTED` (`Dispute` fraud kill-switch; when killing a terminal `ACCEPTED` node, `TX_VOIDED(target)` atomically pops `ACCEPTED` off `active_chain` first so descendants become `TAINTED`, then `NODE_REJECTED(DISPUTE)` tombstones the reverted active stage).
4. `TX_VOIDED(target_tx_id)` — appended exclusively by `Dispute Gate` when a dispute is upheld (undo or redo).

### 2.2 Pure Stack-Based Projection: `project(events, now)`
Designed as a small, total, deterministic fold suitable for formal verification in Rust:

- State tracked during fold:
  - `active_chain`: currently living linear sequence of non-voided transitions.
  - `redo_stack`: the most recently voided suffix (plus `void_depth` counter on the active undo/redo chain).
  - `total_voids`: lifetime count of `TX_VOIDED` events on this node.
  - `cooldown_until`: timestamp until which new forward progress is blocked after an undo.
  - `stage_deadline`: active stage expiration timestamp (null when terminal).
- **Forward push (`STAGE_ADVANCED`, `NODE_REJECTED`):**
  - Requires `now < stage_deadline` (not expired) and `now >= cooldown_until` (not in post-undo appeal cooldown).
  - Appends event to `active_chain` and **clears `redo_stack`**, permanently sealing any previously voided branch (**Truncate on Forward Progress**).
  - Sets fresh `stage_deadline = event.ts + stage_ttl` if entering an active stage (`VERIFIED`, `EVIDENCED`), else `null`.
- **Undo (`TX_VOIDED(target)` where `target` is in `active_chain`):**
  - Requires `total_voids < max_voids_per_node` and `target` is not `NODE_CREATED`.
  - Pops `target` and all transitions **above** it from `active_chain` into `redo_stack` (**causal prefix suspension**), setting `void_depth = 1`.
  - Sets `cooldown_until = void_ts + direction.appeal_cooldown_sec`.
  - Resets `stage_deadline = cooldown_until + stage_ttl` so the reverted active stage starts a full fresh TTL once forward progress unlocks (never insta-expires).
- **Redo (`TX_VOIDED(tx_void)` where `tx_void` is the current top void on `redo_stack`):**
  - Requires `redo_stack` is non-empty (not sealed by a newer forward commit) and `void_depth < MAX_VOID_DEPTH`.
  - Restores the popped suffix back onto `active_chain`, increments `void_depth`, clears `cooldown_until`, and recomputes `stage_deadline` (fresh TTL from `redo_ts` if restoring an active stage).
- **Fraud Kill-Switch:** Atomic DB transaction appending `TX_VOIDED(target_tx_id)` (where `target_tx_id` is an active transition — **never** a Redo appealing an Undo that restores a terminal stage) followed by `NODE_REJECTED(gate=DISPUTE, reason=...)` on the reverted active stage, immediately tombstoning the node as `REJECTED` while ensuring any popped `ACCEPTED` transition is removed from `active_chain` so structural descendants become `TAINTED`. Attempting `UPHOLD_KILL` on a Redo target that restores a terminal stage MUST fail with `409 INVALID_TRANSITION`.

### 2.3 Linear History, Cooldown & Finality Guarantees
- **Unified Linear History Policy (`appeal_cooldown_sec` + Truncate on Forward Progress):**
  - During `[void_ts, void_ts + appeal_cooldown_sec)`, **appeals/redos ARE allowed** while **new forward progress is BLOCKED**. This prevents an adversary from rushing through a new forward transition immediately after an undo to seal it before the affected party can appeal.
  - Once `now >= cooldown_until`, forward progress unlocks. As soon as a new forward transition commits, `redo_stack` is cleared and the void is permanently sealed so history can never fork.
  - Directions wanting zero rollback latency (e.g., fast trusted v1 tests) set `appeal_cooldown_sec = 0`.
  - **Nested Rollback Appeal Protection (H1):** A deeper `TX_VOIDED` performed while an earlier rollback's `appeal_cooldown_sec` has not elapsed MUST NOT prematurely shorten or clear the earlier rollback's appeal protection on subsequent Redo. Either preserve a stack of undo/cooldown frames or retain monotonic `cooldown_until` so `undo(tx4) → undo(tx3) → redo(tx3)` cannot bypass `tx4`'s appeal window.
- **Non-Rejecting Limits (`MAX_VOID_DEPTH` & `max_voids_per_node`):**
  - Reaching `MAX_VOID_DEPTH` does **not** reject the node; it makes the current decision on that transition chain **final / un-appealable**.
  - Reaching `max_voids_per_node` does **not** reject the node; it disables further TTL-resetting rollbacks on that node (guaranteeing **Bounded Liveness** so the active TTL clock cannot be reset indefinitely).
  - **Historical Replay vs. New-Void Cap Enforcement (Item 19 / Item 7 Clarification):** When `max_voids_per_node` is lowered below a node's existing `historical_void_count`, historical replay (including validating new non-void transitions against existing history) uses `max(current_policy.max_voids_per_node, historical_void_count)` without modifying the locked M1-T/M1-I `avgrs.core` engine so reads and ordinary forward progress remain valid. Authorization of any new `TX_VOIDED` independently enforces the strict current configured cap; all outstanding `OPEN` disputes on nodes where `total_voids >= current_policy.max_voids_per_node` transition to `SUPERSEDED` (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) with their active `DISPUTE_REVIEW` leases invalidated (raising the cap later never reopens `SUPERSEDED` disputes).
  - Rate-limiting / anti-spam / bond slashing for dispute filing remain encapsulated inside `Dispute Gate` (deferred — see [Section 10.2](#102-trust-mechanics-anti-spam--public-hub-economics)).

### 2.4 Pure Derived `EXPIRED` (Option A — Zero DB/Client Mismatch)
- There is **no `NODE_EXPIRED` event** in the event log.
- The DB projection table stores `(base_stage, stage_deadline)` with an index on `stage_deadline`.
- Every SQL query (`GET`, filtered lists, counts, lease claims) and `project(events, now)` evaluate `effective_stage` identically:
  - Active iff `base_stage IN ('PROPOSAL', 'VERIFIED', 'EVIDENCED') AND stage_deadline > now`.
  - `EXPIRED` iff `base_stage IN ('PROPOSAL', 'VERIFIED', 'EVIDENCED') AND stage_deadline <= now`.
- Guarantees zero DB/client mismatch, zero background sweeper, strictly read-only `GET` endpoints, and race-free write checks (`now < stage_deadline` inside the write transaction).
- Expired nodes cannot be disputed or revived; because `EXPIRED` makes no judgment on validity, work may be resubmitted as a fresh `PROPOSAL` linked via `REVISES`.

### 2.5 Derived Transitive `TAINTED` Propagation
- Child `EXPLOIT`/`COMBINED` nodes pin `(parent_node_id, parent_tx_id)` where `parent_tx_id` was the parent's `ACCEPTED` transition at creation time.
- A node is derived `TAINTED` iff any ancestor in its pinned structural lineage has a pinned `parent_tx_id` not currently present in that parent's `active_chain`.
- Undo on a parent immediately quarantines descendants with zero writes to child logs; Redo automatically self-heals them; sealing via a new parent forward transition leaves prior descendants permanently `TAINTED` **unless** explicitly re-anchored via a gated `PARENT_REPINNED` event on `ACCEPTED` children (see [Section 9.2](#92-gated-structural-re-pin--re-anchor-parent_repinned)).
- **Transitive Lease Invalidation (Item 15):** Ancestor rollback permanently invalidates all active stage-advancing work leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) across all transitively `TAINTED` descendants (even when a descendant's own `pinned_tx_id`, `active_chain`, and `total_voids` are unchanged) while leaving `DISPUTE_REVIEW` leases on descendants intact. Subsequent `RENEW` or `SUBMIT` using an invalidated lease returns `409 STAGE_INVALIDATED`. Ancestor `Redo` restores eligibility for fresh lease claims, but never resurrects previously invalidated leases.
- **Partial Evidence Preservation During Temporary Quarantine (Item 16):** Committed `PENDING` evidence attestations on a temporarily `TAINTED` descendant are preserved while in-flight leases are invalidated, new evidence collection is blocked, and `stage_deadline` continues ticking. If ancestor `Redo` restores the exact pinned dependency before `stage_deadline`, collection resumes toward quorum using the preserved attestations (original contributors remain excluded from reclaiming the same attempt). A rollback of the descendant's own stage attempt still invalidates its partial attestations via `attempt_epoch`.

### 2.6 Decoupled Dispute Pool & Optimistic Forward Progress
- Disputes live as a **separate Direction-scoped entity** (`OPEN → DISMISSED | EXPIRED | SUPERSEDED | UPHELD_ROLLBACK | UPHELD_KILL`) with a bounded `dispute_ttl`.
- **Optimistic Liveness:** An `OPEN` dispute does **not** freeze forward transitions on the node. If the dispute is dismissed/expired, forward progress is already ahead; if upheld, causal prefix rollback cleanly suspends dependent work.
- **Client Visibility & Opt-In Protection:**
  - Node and lease responses include a lightweight derived summary: `disputes: { open_count, contested_tx_ids }`.
  - Dispute resolvers poll the dedicated open-disputes pool.
  - Work clients (Auditors / Evidencers) pass an opt-in `exclude_disputed: bool` filter when claiming leases so expensive compute or wet-lab operators can skip contested nodes while cheap compute runs optimistically.

### 2.7 Critical Paths Earmarked for Future Rust v1.0 Formal Verification
1. `project(events, now)` determinism, stack linear-history seal, causal prefix pop/restore, `MAX_VOID_DEPTH` & `max_voids_per_node` bounds.
2. Bounded Liveness: no infinite TTL-extension cycles exist.
3. Structural DAG acyclicity + single-Direction confinement + pinned-parent `ACCEPTED` precondition.
4. Transitive `TAINTED` derivation soundness (quarantine on undo, self-heal on redo, permanence after seal).

---

## Stage 3: Directions, Graph Topology & Deterministic Synthesis *(Finalized)*

See [AVGRS-Graph-Topology.mmd](./AVGRS-Graph-Topology.mmd).

### 3.1 Research Directions: Lifecycle & Immutability
- **Lifecycle:** `PENDING_APPROVAL → ACTIVE → ARCHIVED` (plus `DENIED` if rejected during approval).
  - Self-hosted/v0.1 deployments may auto-approve into `ACTIVE`; a future Public Hub gates `PENDING_APPROVAL → ACTIVE` through moderators/governance.
  - `ARCHIVED` blocks new `PROPOSAL` submissions while keeping all historical nodes, artifacts, and cross-direction citations readable permanently.
- **Strict Semantic/Execution Immutability (protects the Oracle Property):**
  - Once `ACTIVE`, a Direction's evaluation contract **never mutates**: `hypothesis_schema`, `verification_rubric`, `execution_profile` (`runner_type`, `input_slots`, `evidence_schema`, `output_slots`), `acceptance_criteria`, and `indexed_metrics`.
  - Breaking rubric/benchmark upgrades require registering a **new Direction** (optionally carrying `supersedes_direction_id`) and porting winning methods over as `NOVEL` + `PORTED_FROM` so they are cleanly re-verified under the new contract.
- **Admin-Tunable Operational Knobs (Prospective Only):**
  - Operational timers & metadata (`stage_ttls`, `appeal_cooldown_sec`, `dispute_ttl`, `max_voids_per_node`, `max_concurrent_leases`, `max_lease_ttl`, `description`/runner repo links) are admin-tunable on an `ACTIVE` Direction.
  - Changes apply **prospectively** to newly entered stages/leases only — never retroactively shortening an existing `stage_deadline` or `lease_until`.
  - *Deferred:* Multi-owner / multi-admin Directions (`direction_admins` — see [Section 10.1](#101-full-production-identity-oauthoidc--governance-pre-public-hub--rust-v10)).

### 3.2 Two Strictly Separated Graph Layers

#### Layer A — Structural Lineage Edges (In-Direction Strict DAG, Immutable at `NODE_CREATED`)
- Every node declares exactly one `lineage_kind` at `NODE_CREATED`:
  - `NOVEL`: 0 structural parents
  - `EXPLOIT`: 1 structural parent `[(parent_node_id, parent_tx_id)]`
  - `COMBINED`: 2 distinct structural parents `[(p1_id, p1_tx), (p2_id, p2_tx)]`
- **Deterministic Server Preconditions at `NODE_CREATED`:**
  1. Every parent exists in the **same `direction_id`** (Direction Isolation).
  2. Every pinned `parent_tx_id` is currently in `parent.active_chain` and represents an **`ACCEPTED`** transition.
  3. No parent is currently **`TAINTED`** (blocks branching fresh work off a quarantined subtree).
  4. Strict DAG acyclicity holds **by construction** (parents must already exist and be `ACCEPTED` before child creation).
- **Propagates `TAINTED`:** Rolling back any ancestor's pinned `parent_tx_id` transitively taints descendants.

#### Layer B — Global Informational / Citation Edges (Non-Tainting, Combinable with Structural Lineage)
Informational edges are kept strictly separate from `NOVEL`/`EXPLOIT`/`COMBINED` because they carry different direction/stage/taint rules and compose alongside structural lineage (e.g., an `EXPLOIT` of Parent `P` that also `REVISES` failed child `C1`, or a `NOVEL` node in Direction B that is `PORTED_FROM` Direction A):
- **Proposal-time edges (pinned to `NODE_CREATED`, non-tainting):**
  - `REVISES`: same-direction informational link to **any** prior node in the same Direction (`REJECTED`, `EXPIRED`, `TAINTED`, active, or healthy `ACCEPTED`). Because `REVISES` is strictly informational and non-tainting, revising a healthy `ACCEPTED` node is intentional and does **not** invalidate, void, or taint the target node or its descendants.
  - `PORTED_FROM`: cross-direction link to an `ACCEPTED` node in another Direction. Because Direction B independently re-verifies and re-evidences the ported node, a later rollback in Direction A does **not** taint Direction B.
- **Acceptance-time edges (pinned to `STAGE_ADVANCED → ACCEPTED`, `ACCEPTED`-only):**
  - `SUPPORTS` / `CONTRADICTS`: global claims linking this node to any node across any Direction.
  - **`REJECTED` never emits `SUPPORTS` or `CONTRADICTS`:** `REJECTED` means the attempt failed to clear Semantic or Acceptance gates (did not establish what it set out to prove), **not** that it proved the negation. A valid negative result / refutation passes verification, evidence, and acceptance to become **`ACCEPTED`**, and *then* emits `CONTRADICTS`.
  - **Lifecycle coupling:** Pinning `SUPPORTS`/`CONTRADICTS` to `tx_accepted` means if `tx_accepted` is later `TX_VOIDED`, those edges automatically become inactive via the same `active_chain` check.

### 3.3 Lightweight Canonical `ExternalRef` Index
- The server maintains a small, domain-blind global index of canonicalized external identifiers (`external_refs(ref_id, canonical_uri)` + `node_external_refs(node_id, ref_id)` — e.g., `arxiv:1612.00796`, `doi:10.1038/...`, or normalized URLs).
- Stores **zero** prose summaries or domain categories (unlike legacy `db_cli.py`'s `KNOWN_BASELINE`/`KNOWN_DEAD_END`).
- Enables cross-Direction lookup (`GET /external-refs?uri=...`) to find every node across all Directions citing a given paper, RFC, or repository.

### 3.4 Deterministic Graph-Only Synthesis & Domain-Blind `indexed_metrics`
- **Zero LLMs on the server.** Human-readable prose synthesis / literature reviews happen client-side on demand using the caller's own LLM quota over queried subgraphs.
- **Deterministic updates on `ACCEPTED`:** Node joins the Direction's eligible parent frontier, its acceptance-pinned `SUPPORTS`/`CONTRADICTS` edges activate, and its declared `indexed_metrics` are indexed.
- **Direction-declared `indexed_metrics` (RFC 6901 JSON Pointers):**
  - Each Direction optionally maps metric names to JSON Pointers inside its `evidence_schema` plus sort order and optional `aggregation` (`"median" | "mean" | "min" | "max"`, default `"median"` — e.g., `"primary_score": { "pointer": "/metrics/primary_score", "order": "desc", "aggregation": "median" }` for ML; `"fmax_mhz": { "pointer": "/synthesis/fmax_mhz", "order": "desc" }` for Verilog; `{}` for Lean 4 proofs).
  - The server extracts those declared numeric fields generically into a `node_metrics(node_id, metric_name, value)` SQL index without hardcoding domain columns, powering fast server-side frontier queries (`GET /directions/{id}/frontier?sort_by=...&exclude_tainted=true`) for thin Proposer clients.
  - **Multi-Evidencer Missing/Optional Metric Aggregation (Item 17):** For `median | mean | min | max`, aggregate only present, non-null numeric values per declared metric (omit missing/null values; never substitute `0`). If all contributing payloads omit a metric or supply `null`, leave that metric unindexed. Required metric presence is enforced via `evidence_schema`; M1 rules rejecting booleans, non-numeric values, and non-finite numbers still apply. For an even number of observations, `median` is the arithmetic mean of the two middle values.

---

## Stage 4: Gate Interfaces, Ingress Auth & Pull-Based Lease Protocol *(Finalized)*

See [AVGRS-Client-Server-Leases.mmd](./AVGRS-Client-Server-Leases.mmd).

### 4.1 Ingress `AuthPolicy` (Gate 0 — Separate From Lifecycle Gates)
- Authentication, authorization, and admission live at the **HTTP ingress boundary** (`AuthPolicy.authorize(actor, action, direction)`), covering all mutating actions: `CREATE_DIRECTION`, `ADMIN_DIRECTION`, `SUBMIT_PROPOSAL`, `UPLOAD_ARTIFACT`, `CLAIM_LEASE(work_kind)`, and `OPEN_DISPUTE`.
- Keeps auth/anti-spam completely out of the 6-stage node state machine and `project(events, now)`.
- **v0.1 placeholder:** Bearer API token → `actor_id` + basic role check (configurable as open for local dev or token-gated). Future Public Hub swaps in OAuth/GitHub/ORCID, per-Direction allowlists, rate limits, and anti-Sybil rules behind the same interface.

### 4.2 Black-Box Gate Contract (`PENDING | COMMIT | DENY`)
All 4 scientific/adjudication Gates share one pure decision signature between client submissions and the server's event appender (no Gate writes directly to DB tables):
- **Input:** `(direction_config, projected_node_state, prior_stage_attestations, incoming_submission)`
- **Output:**
  - `PENDING` — attestation recorded in `stage_attestations`; threshold not yet reached (supports future `N`-of-`M` quorum audits and multi-lab evidence collection without state-machine changes).
  - `COMMIT(events)` — threshold met; server atomically appends the resulting `NodeEvent`(s) referencing the contributing attestation receipt(s) and completes the lease.
  - `DENY(reason)` — invalid or unauthorized submission (`4xx`, no state change).

#### Gate Policies & v0.1 Placeholders
1. **`Semantic Gate` (`PROPOSAL → VERIFIED | REJECTED`):**
   - v0.1: Single Auditor holding a `SEMANTIC_AUDIT` lease submits `{ verdict: "PASS" | "FAIL", rubric_receipt }` → immediate `COMMIT`.
2. **`Evidence Gate` (`VERIFIED → EVIDENCED`):**
   - Evidencer(s) holding `EVIDENCE_RUN` leases upload required `output_slots` + submit `evidence_payload` matching `evidence_schema`.
   - **Multi-evidencer support (native via `PENDING | COMMIT`):** Directions specify `required_evidence_count` (`k`, default `1` in v0.1). When `k > 1` (e.g., multi-lab replication), distinct `actor_id`s submit immutable bundles into `stage_attestations` (`PENDING` until `k` arrive), then a single `COMMIT(STAGE_ADVANCED → EVIDENCED)` bundles all `k` submissions for `Acceptance Gate` to inspect together.
   - **Failure boundary (preserves Stage Isolation):**
     - *Host/runner infrastructure failure* (Docker crash, host OOM, API outage) → runner calls `RELEASE` (node stays `VERIFIED` for retry).
     - *Candidate failure* (candidate code crash, guardrail violation, negative assay) → submitted as empirical evidence (`EVIDENCED`), then `Acceptance Gate` evaluates and transitions to `REJECTED`.
   - *Post-`ACCEPTED` replication/refutation:* Never mutates an `ACCEPTED` node — submit a new node emitting `SUPPORTS` / `CONTRADICTS`, or open a `Dispute` with counter-evidence.
3. **`Acceptance Gate` (`EVIDENCED → ACCEPTED | REJECTED`) — `REVIEWER_LEASE` Only:**
   - **No server-side `AUTO_RULE`:** An untrusted Evidencer must never be able to self-accept forged metrics or bogus `"proved": true` output.
   - All Directions use **`REVIEWER_LEASE`** (`ACCEPTANCE_REVIEW` lease). For computer-verifiable domains (e.g., Lean 4 or ML benchmarks), the Acceptance Reviewer client itself may be an **automated independent re-verification bot** that re-runs the compiler/benchmark on the pinned artifacts and submits its independent verification receipt.
   - **Anti-self-attestation invariant:** `acceptance_actor_id != evidence_actor_id` (enforced by default in multi-actor mode; toggleable off for single-actor local dev).
   - Acceptance `PASS` may attach validated `SUPPORTS`/`CONTRADICTS` edges pinned to `tx_accepted`.
4. **`Dispute Gate` (`Dispute OPEN → UPHELD_ROLLBACK | UPHELD_KILL | DISMISSED`):**
   - v0.1: Single Direction Admin / Trusted Arbiter claims a `DISPUTE_REVIEW` lease and submits the verdict.

### 4.3 Unified Pull-Based Lease Protocol
All 4 pull-based worker roles (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, `DISPUTE_REVIEW`) share one lease mechanism (Proposers do not lease; they read Frontier and `POST` new proposals freely):

- **`CLAIM` (`POST /leases/claim`):**
  - Filter by `work_kind`, `direction_ids?`, `runner_types?`, `exclude_disputed?`, `requested_ttl_sec?`, `worker_id`.
  - Atomically selects an eligible item (`stage_deadline > now`, `cooldown_until <= now`, `available_at <= now`, active lease count `< max_concurrent_leases`, unique active lease per `(item, actor_id)`).
  - Pins the lease to the node's current active head **`pinned_tx_id`**, clamping `lease_until = min(now + requested_ttl_sec, now + max_lease_ttl, stage_deadline)`.
  - Returns `(lease_id, claim_token, lease_until, pinned_tx_id)` + node snapshot, `ArtifactRef`s, and `disputes` summary.
- **Visibility & Long-Running Work (No Lease-Free Dark Mode):**
  - Leases are always required so contributors never collide blindly.
  - Directions tune `max_concurrent_leases` (typically `== required_evidence_count`: `1` for exclusive GPU runs, `k` for multi-lab wet-lab replication or parallel quorum audits) and `max_lease_ttl` (e.g., 15 min with heartbeats for GPU runners vs. 14 days for wet-lab operators).
  - Node listings expose `active_lease_count` and `max_concurrent_leases` so contributors immediately see which nodes are already claimed.
- **`RENEW` (`POST /leases/{lease_id}/renew`):**
  - Requires `claim_token`; extends `lease_until` (bounded by `stage_deadline`).
  - Verifies `pinned_tx_id` is still the node's active head and the lease has not been permanently invalidated by a local or ancestor rollback (Item 15) — if invalidated, returns **`409 Conflict (STAGE_INVALIDATED)`** immediately so runners can abort early and save compute/lab effort (even if an ancestor was subsequently restored via `Redo`).
- **`SUBMIT` (`POST /leases/{lease_id}/submit`):**
  - Requires `claim_token` + **`Idempotency-Key`** header + valid `pinned_tx_id`; routes payload into the target Gate.
- **`RELEASE` (`POST /leases/{lease_id}/release`):**
  - Graceful surrender on infra error with optional `retry_after_sec` backoff.
- **Derived Lease Expiry:** Active iff `lease_until > now` (zero background reaper; stale tokens get `409 Conflict (LEASE_EXPIRED)`).
- **Claim/Submit Actor Eligibility Parity (Invariant 6):**
  - **Single pure predicate:** One helper (`lease_actor_eligibility_error`) governs per-`(work_kind, actor_id, direction, prior_attestations, attempt_epoch, pinned_tx_id)` eligibility across `claim_lease_atomic`, the target `Gate` (`QuorumEvidenceGate`, `ReviewerLeaseAcceptanceGate`), and `StateStore._attest` — always filtering attestations by `gate == EVIDENCE` (plus `attempt_epoch` and `pinned_tx_id` for `EVIDENCE_RUN`). Any future stage role-separation rule (`auditor != created_by`, `reviewer != created_by`, `arbiter != opened_by`) plugs into this same predicate.
  - **No guaranteed-to-fail leases:** Never issue a lease to an actor already ineligible under immutable or committed state at claim time (e.g., an evidence contributor claiming `ACCEPTANCE_REVIEW` when `allow_self_attestation=False`).
  - **Live authz re-check on finalize (after Item 18 replay):** After actor-scoped `2xx` idempotency lookup, `submit_lease` and `renew_lease` re-evaluate `AuthPolicy.authorize(..., AuthAction.CLAIM_LEASE, direction=direction, work_kind=work_kind)` so revoked permissions cannot renew or finalize an already-held lease. `release_lease` stays allowed for the authenticated lease holder (`require_lease_actor` + `claim_token`) so revoked workers can surrender slots cleanly instead of stranding capacity until `lease_until`.
  - **Consistent Direction-admin source:** Pass the concrete `DirectionRecord` into `AuthPolicy.authorize` on claim/renew/submit, and derive `GET /api/v1/me`'s `admin_direction_ids` strictly from the same authoritative grant source enforced by `AuthPolicy` (never untrusted `config.metadata["admin_actor_ids"]`).
- **Reference Evidence Client #1 (`hidden_benchmark`):** Adapts `hidden_benchmark/daemon.py` to drop direct SQLite writes, `.daemon_heartbeat`, and `state/queue/pending/` — looping `CLAIM (runner_type="avgrs.official/cl-gpu-docker-v2", exclude_disputed=true)` → download & SHA-256 verify `candidate_bundle` → run air-gapped Docker while pulsing `RENEW` → upload output artifacts → `SUBMIT` (or `RELEASE` on host/Docker error).

---

## Stage 5: v0.1 REST API Contract, Decoupled Adapters & TDD Implementation Roadmap *(Finalized)*

### 5.1 API Conventions, Error Envelope & Deterministic Test Clock
- **Versioned prefix:** `/api/v1/...`
- **Canonical structured error envelope** (machine-readable codes asserted by HTTP black-box conformance tests):
  ```json
  { "error": { "code": "STAGE_INVALIDATED", "message": "...", "details": {} } }
  ```
  - Core stable error codes: `UNAUTHORIZED`, `FORBIDDEN`, `RATE_LIMITED`, `NOT_FOUND`, `SCHEMA_VALIDATION_FAILED`, `INVALID_LINEAGE`, `PARENT_NOT_ACCEPTED`, `PARENT_TAINTED`, `DIRECTION_NOT_ACTIVE`, `STAGE_EXPIRED`, `APPEAL_COOLDOWN_ACTIVE`, `VOID_LIMIT_REACHED`, `STAGE_INVALIDATED`, `LEASE_EXPIRED`, `SELF_ATTESTATION_FORBIDDEN`, `ARTIFACT_HASH_MISMATCH`, `ARTIFACT_SIZE_EXCEEDED`, `ARTIFACT_MEDIA_TYPE_MISMATCH`, `IDEMPOTENCY_CONFLICT`.
- **Transactional Idempotency & Precedence (Item 18):** All mutating `POST` endpoints accept `Idempotency-Key` (scoped per `(actor_id, endpoint, key)` inside the same `StateStore` SQL write transaction for crash-safe exactly-once replay). `IdempotencyStore` caches **only committed `2xx` responses** (never `4xx`/`5xx` error responses). Authenticate the caller and resolve the actor-scoped idempotency record **before** current lifecycle, lease, stage, cooldown, or taint checks: an identical retry of a previously committed `2xx` request returns the original HTTP status and response body with zero re-applied side effects (never appending duplicate events, recreating attestations, or resurrecting invalidated leases), even if the lease subsequently expired or the node advanced, was voided, or became `TAINTED`. Reusing the same scoped key with a different request fingerprint returns `409 IDEMPOTENCY_CONFLICT`.
- **Cursor Pagination:** `?cursor=...&limit=50` across all list and frontier endpoints (avoids offset drift under concurrent writes).
- **Deterministic Test Clock (`--test-clock`, Strictly Dev/Test Only — Item 20):**
  - `GET /api/v1/_test/clock` returns `{ "now": <float> }` (current persisted logical timestamp) alongside `POST /api/v1/_test/clock/advance` (`{ "seconds": <number >= 0> }`, where `0` is a valid no-op read returning `{ "now": <float>, "advanced_by": 0.0 }`), enabling the HTTP-only conformance suite to read and advance the server's logical clock deterministically for TTL expiry, `appeal_cooldown_sec`, `dispute_ttl`, and lease expiry instantaneously with zero `sleep()` flakiness.
  - **Persistence Across Restarts:** When `--test-clock` is enabled, the logical timestamp is persisted alongside the test database. Restarting the server against the same persistent state neither rewinds nor advances simulated time; all stage deadlines, appeal cooldowns, dispute deadlines, and lease expirations retain their absolute logical timestamps, and simulated time advances exclusively through the authorized test-clock endpoint.
  - **Hard production guard:** Disabled by default. In the Python prototype, neither test-clock route (`GET /api/v1/_test/clock`, `POST /api/v1/_test/clock/advance`) is mounted (`404` in production) unless `--test-clock` is explicitly passed. In Rust v1.0, both routes are gated behind a compile-time Cargo feature (`#[cfg(feature = "test-clock")]`) so they are physically compiled out of release binaries.

### 5.2 v0.1 Endpoint Surface

#### Directions
- `POST /api/v1/directions` — Register a Direction (`PENDING_APPROVAL`, or `ACTIVE` if auto-approve is enabled).
- `GET /api/v1/directions` — List Directions (`?status=&runner_type=&cursor=&limit=`).
- `GET /api/v1/directions/{direction_id}` — Fetch full immutable contract + operational config.
- `POST /api/v1/directions/{direction_id}/approve` | `.../deny` | `.../archive` — Admin lifecycle transitions.
- `PATCH /api/v1/directions/{direction_id}/config` — Prospective updates to admin-tunable operational knobs only (`stage_ttls`, `appeal_cooldown_sec`, `dispute_ttl`, `max_voids_per_node`, `max_concurrent_leases`, `max_lease_ttl`, `metadata`). Semantic/execution fields are rejected.

#### Content-Addressed Artifact Store (`BlobStore`)
- `POST /api/v1/artifacts` — Single-request streaming raw byte upload (`Content-Type: <media_type>`, optional `X-Expected-Sha256` integrity assertion, 100 MB per-blob cap in v0.1). Server always computes the authoritative SHA-256 while streaming (returning `400 ARTIFACT_HASH_MISMATCH` if `X-Expected-Sha256` differs), deduplicates atomically, and returns `{ sha256, media_type, size_bytes, created_at }`.
- `HEAD /api/v1/artifacts/{sha256}` — Existence & metadata check (lets clients skip duplicate uploads).
- `GET /api/v1/artifacts/{sha256}` — Stream raw immutable bytes (never JSON/base64 wrapped) with `Content-Type`, `Content-Length`, `ETag: "<sha256>"`, and `Cache-Control: immutable`.

#### Nodes, Events & Client-Side Graph Traversal Queries
- `POST /api/v1/directions/{direction_id}/nodes` — Submit self-contained `PROPOSAL` (`lineage_kind`, `parents`, `payload`, `input_artifacts`, `informational_edges` [`REVISES`/`PORTED_FROM`], `external_refs`).
- `GET /api/v1/directions/{direction_id}/nodes` — List nodes (`?stage=&exclude_tainted=&exclude_disputed=&cursor=&limit=`) with projected `effective_stage`, `tainted`, `disputes` summary, `active_lease_count`, `max_concurrent_leases`, `stage_deadline`, and `cooldown_until`.
- `GET /api/v1/directions/{direction_id}/frontier` — Eligible `ACCEPTED` non-`TAINTED` parent frontier with `?sort_by=<indexed_metric>&order=asc|desc&exclude_disputed=true`.
- `GET /api/v1/directions/{direction_id}/graph` — Compact Direction-wide topology export (lightweight nodes, edges, stages, and `indexed_metrics` without artifact blobs) for local client traversal and prose synthesis.
- `GET /api/v1/nodes/{node_id}` — Full projected node state (`active_chain`, `redo_stack` metadata, `tainted` + root cause, `disputes`, `metrics`, `parents`, active informational edges, `external_refs`).
- `GET /api/v1/nodes/{node_id}/events` — Raw append-only `NodeEvent` log (`seq = 1..N`).
- `GET /api/v1/nodes/{node_id}/lineage` — Directed neighborhood query (`?direction=ancestors|descendants|both&depth=3&include_informational=true`).
- `POST /api/v1/graph/subgraph` — Multi-seed "connect the dots" subgraph extraction (`{ seed_node_ids, depth, include_informational, include_cross_direction }`).
- `GET /api/v1/edges` — Filterable edge query (`?relation=&direction_id=&cursor=&limit=`).
- `GET /api/v1/external-refs?uri=...` — Cross-Direction lookup of all nodes citing a canonicalized DOI / arXiv / URL.

#### Unified Pull-Based Leases
- `POST /api/v1/leases/claim` — Claim lease (`work_kind`, `direction_ids?`, `runner_types?`, `exclude_disputed?`, `requested_ttl_sec?`, `worker_id`). Returns `200` with lease + pinned node snapshot, or `204 No Content` when empty.
- `POST /api/v1/leases/{lease_id}/renew` — Heartbeat (`claim_token`, `extend_sec?`). Returns `409 STAGE_INVALIDATED` immediately if rolled back mid-run.
- `POST /api/v1/leases/{lease_id}/submit` — Gate submission (`claim_token`, `Idempotency-Key`, payload/verdict/artifacts/citations). Returns `{ gate_outcome: "PENDING" | "COMMIT", tx_ids, effective_stage }`.
- `POST /api/v1/leases/{lease_id}/release` — Infra-error surrender (`claim_token`, `reason`, `retry_after_sec?`).

#### Dispute Pool & System
- `POST /api/v1/nodes/{node_id}/disputes` — Open dispute targeting a non-`NODE_CREATED` `target_tx_id` (fails fast with `409` on `EXPIRED` nodes or exhausted void limits).
- `GET /api/v1/disputes` — Filterable Direction-scoped pool (`?direction_id=&status=OPEN&node_id=&cursor=&limit=`).
- `GET /api/v1/disputes/{dispute_id}` — Dispute detail + resolution (`OPEN | DISMISSED | EXPIRED | SUPERSEDED | UPHELD_ROLLBACK | UPHELD_KILL`). Resolved via `DISPUTE_REVIEW` lease submit.
- `GET /api/v1/health` — Readiness + protocol/schema version.
- `GET /api/v1/_test/clock` *(dev/test only — `--test-clock` / `#[cfg(feature = "test-clock")]`; `404` in production)* — Read current persisted logical timestamp `{ now }`.
- `POST /api/v1/_test/clock/advance` *(dev/test only — `--test-clock` / `#[cfg(feature = "test-clock")]`; `404` in production)* — Advance persisted logical clock by `seconds >= 0` (`0` is a no-op read returning `{ now, advanced_by: 0.0 }`).

### 5.3 Decoupled Service & Storage Adapters (SQL-First, Zero Over-Engineering)
To keep v0.1 dead simple while ensuring every stateful component swaps cleanly for scale/prod without rewriting core logic:
- **Transport-Agnostic Service Layer (`src/avgrs/service/`):** All business logic lives behind transport-agnostic service handlers. Both the **FastAPI REST API** and an **MCP server endpoint** mount over the exact same service layer — allowing LLM agent swarms to natively simulate real user behavior, edge cases, failure modes, and adversarial attack surfaces via MCP without custom glue code.
- **`StateStore` (Coarse Domain-Atomic Operations):** Exposes transactional domain methods (`create_node_atomic`, `claim_lease_atomic`, `commit_gate_events_atomic`, graph/frontier queries).
  - v0.1: `SqliteStateStore` (WAL mode; SQL also handles all graph/lineage/subgraph queries — no separate graph DB unless SQL actually becomes a bottleneck).
- **`IdempotencyStore` (Transactional Inside `StateStore`):** Stored in the same SQL write transaction as the mutation for crash-safe exactly-once guarantees with zero extra fsync or distributed two-phase commit.
- **`BlobStore` (`put_stream`, `head`, `get_stream`, `delete`):**
  - v0.1: `LocalFsBlobStore` (`<blob_root>/<sha256[:2]>/<sha256>`).
- **`RateLimiter`:** Decoupled behind `AuthPolicy` (in-memory token bucket in v0.1).
- **`LeaseScheduler`:** Small pluggable ordering/priority hook used during `claim_lease_atomic` (earliest-deadline-first / FIFO in v0.1).
- **`EventSink`:** Post-commit notification hook (`NoopEventSink` in tests; SSE broadcaster for the live UI dashboard).

*(Planned post-v0.2 adapter swaps — Postgres, S3/R2/MinIO, Redis, fair-share scheduling, Redis/NATS pub-sub — are tracked in [Section 10.3](#103-infrastructure--adapter-scale-swaps).)*

### 5.4 TDD Implementation Roadmap (Locked Test Sub-Stages → Swarm Implementation)
Every milestone locks its interface contract and test suite **first** (`-T`), before implementation (`-I`) runs against the locked tests without modifying them:

1. **M1-T → M1-I — Pure Core & Event Engine (`src/avgrs/core/`):**
   - **M1-T:** Lock pure data models, `project(events, now)` contract, transitive `TAINTED` rules, JSON Pointer `indexed_metrics` extraction, `ExternalRef` canonicalization, and exhaustive unit + property-based tests (Hypothesis).
   - **M1-I:** Implement `src/avgrs/core/` until all M1-T tests pass.
2. **M2-T → M2-I — HTTP Black-Box Conformance Suite FIRST → Server SECOND (`tests/conformance/` → `src/avgrs/server/`):**
   - **M2-T:** Freeze exact OpenAPI / JSON schemas and error codes; write the locked **HTTP-only black-box conformance test suite** (zero internal `src/avgrs` imports, driven by `httpx` + `--test-clock`) covering every invariant across Stages 1–5.
   - **M2-I:** Implement `src/avgrs/service/` and `src/avgrs/server/` (`SqliteStateStore`, `LocalFsBlobStore`, `AuthPolicy` + in-memory `RateLimiter`, `LeaseScheduler`, `EventSink`, 4 Gate v0.1 placeholders, FastAPI REST + MCP transport) against the locked M2-T suite.
3. **M3-T → M3-I — Reference Client SDK & Starter Runner (`src/avgrs/client/`):**
   - **M3-T:** Lock client SDK and end-to-end runner integration tests.
   - **M3-I:** Implement thin `AvgrsClient` (`httpx`), a **fast starter computer-verifiable Direction & runner** (e.g., Lean 4 proof checker or mini chess-bot arena) for rapid swarm simulation, plus the HTTP-only adapter for `hidden_benchmark/daemon.py` (`avgrs.official/cl-gpu-docker-v2`) and minimal Auditor / Acceptance Reviewer clients.
4. **M4 — Rust v1.0 Port & Formal Verification:**
   - Port `core/` to Rust with formal verification (Kani / Verus) on `project(events, now)`, Bounded Liveness, DAG acyclicity, Direction isolation, transitive taint, and **Claim/Submit Actor Eligibility Parity** (`claim_eligible(s, a, w, i) ⟺ submit_eligible(s, a, w, i)` over the same state snapshot `s`, using a single shared Rust predicate plus state-transition Kani/Verus proofs over the non-IO transition layer; authorization revocation between claim and submit verified as a separate `authorize` precondition property).
   - Validate the Rust HTTP binary directly against the **exact locked M2-T HTTP black-box conformance suite** (built with `--features test-clock` in CI, omitted in release builds).

---

## 6. Architectural Resolutions Supplement (Items 15–20)

Authoritative protocol decisions supplementing items 1–14, locked into the M2-T and M3-T contracts and conformance tests before handoff to implementation (`XX-I`):

| # | Resolution | Required Conformance Scenario |
| :--- | :--- | :--- |
| **15** | **Transitive lease invalidation on ancestor rollback:** Permanent invalidation applies to active stage-advancing work leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) across transitively `TAINTED` descendants (even if the descendant's own `pinned_tx_id`, `active_chain`, and `total_voids` are unchanged) while leaving `DISPUTE_REVIEW` leases on descendants intact. Ancestor `Redo` restores fresh-claim eligibility without resurrecting invalidated leases; `RENEW`/`SUBMIT` on invalidated leases returns `409 STAGE_INVALIDATED`. | `A (ACCEPTED) → B (ACCEPTED) → C (VERIFIED)` with active evidence lease on `C` (and a `DISPUTE_REVIEW` lease on a descendant remaining intact). Undo `A`, redo `A` before `C`'s worker contacts server → verify `C` is healthy again, original stage-advancing lease remains invalid (`409 STAGE_INVALIDATED`), and a fresh claim succeeds. |
| **16** | **Partial evidence preservation during temporary ancestor quarantine:** Preserve committed `PENDING` evidence attestations when a node is temporarily `TAINTED` solely due to ancestor rollback; invalidate active work leases (Item 15), block new collection during quarantine, keep `stage_deadline` ticking. Upon ancestor `Redo` (before expiry), resume using preserved attestations; rollback of the node's own stage attempt still invalidates partial attestations via `attempt_epoch`. | Descendant with `required_evidence_count = 3` has 2 committed attestations. Undo & redo ancestor → verify 1 additional distinct Evidencer completes quorum and the original 2 contributors remain excluded from reclaiming the same attempt. |
| **17** | **Aggregation of missing optional indexed metrics:** `IndexedMetricSpec.aggregation` supports `"median" \| "mean" \| "min" \| "max"` (default `"median"`). Aggregate only present non-null numeric values (omit missing/null, never substitute `0`; leave unindexed if all missing/null; enforce required metrics via `evidence_schema`; keep M1 checks rejecting booleans/non-numeric/non-finite; even-count `median` = arithmetic mean of two middle values). | Evidencers submit `accuracy: [0.91, 0.89, 0.93]` and optional `tier_3: [0.75, missing, 0.81]` → expected `median` aggregation: `{"accuracy": 0.91, "tier_3": 0.78}`. |
| **18** | **Idempotency replay precedence:** `IdempotencyStore` caches **only committed `2xx` responses** (inside the same `StateStore` SQL write tx, never `4xx`/`5xx`). Authenticate caller and resolve actor-scoped idempotency record *before* lifecycle/lease/stage/cooldown/taint checks. Identical retry of a committed `2xx` request returns original HTTP status & body without reapplying side effects (no duplicate events, recreated attestations, or resurrected leases), even after lease expiry, advancement, rollback, or taint. Different fingerprint on same key returns `409 IDEMPOTENCY_CONFLICT`. | Submit evidence successfully (`2xx`), roll back resulting transition, then replay original submission with same `Idempotency-Key` & body → verify original `2xx` response is returned and rolled-back state is unchanged; a failed `4xx` is not cached; a new key using the invalidated lease fails. |
| **19** | **Lowering `max_voids_per_node` while disputes are open (clarifies Item 7):** Historical replay (including validating new non-void transitions against history) uses `max(current_policy.max_voids_per_node, historical_void_count)` without modifying locked M1-T/M1-I core. New `TX_VOIDED` authorization enforces the strict current cap; **all** `OPEN` disputes on nodes where `total_voids >= current_policy.max_voids_per_node` transition to `SUPERSEDED` (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) and invalidate active `DISPUTE_REVIEW` leases (never reopened if cap is raised later). Ordinary forward progress remains permitted. | Accumulate historical voids, open another eligible dispute, claim its `DISPUTE_REVIEW` lease, then lower cap below historical void count → verify historical reads remain valid, dispute becomes `SUPERSEDED` (blocking rollback and kill), review lease is invalidated, new voids are prohibited, raising cap does not reopen `SUPERSEDED`, and valid forward progress still succeeds. |
| **20** | **Deterministic `--test-clock` persistence across restarts:** Mount `GET /api/v1/_test/clock` (`{"now": <float>}`) alongside `POST /api/v1/_test/clock/advance` (`seconds >= 0`, where `0` is a no-op read returning `{"now": <float>, "advanced_by": 0.0}`), both strictly gated by `--test-clock` / Rust `#[cfg(feature = "test-clock")]` (`404` in production). Persist logical timestamp alongside the test DB; restarts against the same persistent state neither rewind nor advance simulated time. | Create active lease & node, advance simulated time, restart server against same DB & blob root → verify `GET /api/v1/_test/clock` and remaining deadlines are unchanged, then advance to exact expiry boundary and verify deterministic expiration. |

### Approved Alignments (Clarifications 1–4)
1. **Item 15 — Stage-Advancing Lease Scope Only:** Transitive lease invalidation on ancestor rollback invalidates **only** stage-advancing work leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on transitively `TAINTED` descendants while keeping `DISPUTE_REVIEW` leases on descendants intact. Ancestor `Redo` restores fresh-claim eligibility without resurrecting invalidated leases (`409 STAGE_INVALIDATED`).
2. **Item 18 — `2xx`-Only Idempotency Caching:** `IdempotencyStore` caches **only committed `2xx` responses** (recorded atomically in the same `StateStore` SQL write transaction — never `4xx` or `5xx`). Caller authentication and actor-scoped idempotency resolution always precede lifecycle, lease, stage, cooldown, and taint checks.
3. **Item 19 — Uniform `OPEN → SUPERSEDED` on Lowered Void Cap:** Lowering `max_voids_per_node` transitions **all** `OPEN` disputes on nodes where `total_voids >= current_policy.max_voids_per_node` to `SUPERSEDED` (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) and invalidates their `DISPUTE_REVIEW` leases. Historical replay uses `max(current_policy.max_voids_per_node, historical_void_count)` without modifying the locked M1-T/M1-I core; raising the cap later does not reopen `SUPERSEDED` disputes; forward progress remains allowed.
4. **Item 20 — `GET /api/v1/_test/clock` & Non-Negative Advance:** Expose `GET /api/v1/_test/clock` returning `{"now": <float>}` alongside `POST /api/v1/_test/clock/advance` accepting `seconds >= 0` (`0` is a valid no-op read returning `{"now": <float>, "advanced_by": 0.0}`). Both routes are mounted **only** under `--test-clock` (Python) / `#[cfg(feature = "test-clock")]` (Rust) and return `404` in production; the logical clock persists across restarts alongside the test DB.

### Testing & Ownership Requirements (Items 15–20)
- Keep portable M2-T conformance assertions strictly **HTTP-only** (external test harness may orchestrate server restarts without importing implementation internals or inspecting DB contents).
- Isolate parallel test workers with dedicated server instances, databases, artifact roots, and logical clocks.
- Preserve the locked M1-T contract and compatibility with existing public interfaces.

---

## 7. Adversarial Review Resolutions & Spec Clarifications (Pre-M4 Lock)

Clarifications and regression contracts captured after the independent M1-I–M3-I adversarial review so ambiguities are resolved unambiguously before Rust v1.0 (M4):

1. **H1 — Nested Rollback Cooldown Protection (`M1 + M2`):** `undo(tx4) → undo(tx3) → redo(tx3)` MUST NOT clear `tx4`'s active `appeal_cooldown_sec` window; forward commits remain blocked with `APPEAL_COOLDOWN_ACTIVE` until the outer appeal cooldown elapses.
2. **H2 — Strict Integer Policy Validation at Registration (`M1 + M2`):** Integer Direction policy/config fields (`max_void_depth`, `max_voids_per_node`, `max_structural_parents`, `max_concurrent_leases`, `required_evidence_count`) MUST reject JSON float values (e.g., `3.0`) at `POST /api/v1/directions` and `PATCH /api/v1/directions/{id}/config` (`400 SCHEMA_VALIDATION_FAILED` / `INVALID_POLICY`) and invoke `validate_policy()` before persisting so an unusable immutable Direction can never be created.
3. **H3 & H4 — Acceptance Validity vs. Direction-Declared Protocol Rules (`M3` Client Clarification):**
   - **No mandatory server/client score cutoff:** In the core AVGRS protocol, `Acceptance Gate` judges **reproducibility, non-tampering, and protocol fidelity**, NOT whether a score beats an arbitrary numeric cutoff. Valid low-scoring experiments should normally be **`ACCEPTED`** (ranked lower on the frontier via `indexed_metrics`), whereas `REJECTED` is for crashed, tampered, non-reproducible, or protocol-violating evidence.
   - **Direction contract authority:** If a specific Direction opts into domain rules in its immutable `acceptance_criteria` (e.g., a starter demo's `min_win_rate`), Acceptance Reviewer clients MUST read and enforce the **Direction's** registered `acceptance_criteria`, never a local hardcoded default.
   - **Experimental comparability via `evidence_schema`:** Protocol parameters affecting comparability (sample size / `games_played`, benchmark tiers, seeds, minimum replicates $n$) belong in the Direction's immutable `evidence_schema` / `execution_profile` so under-sampled submissions are rejected deterministically without trusting the Evidencer.
4. **H5 — Host/Dataset Errors Are `RunnerInfraError` (`M3` GPU Adapter):** Missing/unreadable host dataset files or environment failures emitted by benchmark runners (e.g., `Unable to load tier ... data` / `BENCHMARK_DATA_ERROR`) MUST be classified as `RunnerInfraError` (`RELEASE` lease), never submitted as `CandidateExecutionFailure` empirical evidence.
5. **H6 — Immutable Keyset Cursor Pagination (`M2`):** All paginated endpoints (`/directions`, `/nodes`, `/frontier`, `/edges`, `/disputes`, `/external-refs`) MUST paginate by immutable keyset sort keys (e.g., `(created_at, id)`) rather than looking up the last seen ID in a mutable result set — mutating/resolving an item from page 1 must never skip remaining items or invalidate the cursor.
6. **A1 — `REVISES` Targets Any Same-Direction Node (Intentional):** `REVISES` permits targeting any prior node in the same Direction (including healthy `ACCEPTED` or active nodes) without invalidating or tainting the target.
7. **A2 — `UPHOLD_KILL` Restricted to Active Targets (Never Redo-Restoring-Terminal):** Disputing and killing an `ACCEPTED` node targets an active/accepted transition (e.g., `tx_accepted`), popping it off `active_chain` (tainting descendants) before appending `NODE_REJECTED(DISPUTE)` on the reverted active stage. `NODE_REJECTED(DISPUTE)` intentionally requires an active `from_stage` so killed nodes never leave an `ACCEPTED` transition in `active_chain`. Appealing an Undo (`TX_VOIDED`) admits only `DISMISS` or `UPHOLD_ROLLBACK` (Redo); `UPHOLD_KILL` on a Redo restoring a terminal stage MUST fail with `409 INVALID_TRANSITION`.
8. **Medium Regression Contracts (M1–M9):**
   - **M1:** Stage rollback (`TX_VOIDED`) clears any prior `RELEASE` backoff (`available_at`) for that node so the reverted stage attempt is immediately claimable after cooldown.
   - **M2:** `LeaseWorker` clamps its effective heartbeat interval strictly below the granted lease duration (`min(renew_interval_sec, granted_ttl / 2)`).
   - **M3:** `HiddenBenchmarkEvidenceClient` validates `experiment_id` matches the leased `work_item.node_id` in telemetry provenance.
   - **M4:** `StarterAcceptanceVerifier` scopes claims/verification to Directions matching `STARTER_RUNNER_TYPE` rather than claiming unrelated Directions and triggering backoff.
   - **M5:** Persisting `--test-clock` advances and `Idempotency-Key` records must happen atomically in the same transaction.
   - **M6:** `POST /api/v1/artifacts` records `created_at` from the injected `Clock.now()`, never wall-clock time.
   - **M7:** Positive TTLs that collapse under floating-point addition (`timestamp + ttl <= timestamp`) MUST raise `CoreError(INVALID_POLICY)` / `INVALID_EVENT_LOG` rather than producing an already-expired stage.
   - **M8:** `project()` MUST validate that each event's `.kind` discriminator matches its concrete event class (`CoreError(INVALID_EVENT_LOG)` on mismatch).
   - **M9:** `canonicalize_external_ref()` MUST preserve balanced closing parentheses in DOIs (e.g., SICI DOIs like `10.1002/(sici)...(1)`) and normalize trailing slashes consistently between `doi:...` and `https://doi.org/.../` URLs.

---

## 8. Deferred Work *(Consolidated in [Section 10](#10-deferred-work--post-v02-backlog))*

All parked items, post-v0.2 production blockers (including OAuth/OIDC and multi-owner Direction governance), trust mechanics, adapter scale swaps, and open experiments live in **[Section 10](#10-deferred-work--post-v02-backlog)** so deferred work is tracked in one place.

---

## 9. v0.2 Plan (Subdomain Swarm Testing & Protocol Extensions)

Additive steps planned after v0.1 / v0.1.1 without breaking the locked v0.1 core (`src/avgrs/core/`) or conformance suite (`tests/conformance/`):

### 9.1 Minimalist Multi-User Auth & Agent Onboarding (Invite Link + Username)
Goal: host v0.2 on a subdomain for ~2–5 trusted people to swarm AVGRS with their own agents/MCP clients — no OIDC or email server yet, zero throwaway tables when upgrading to [Section 10.1](#101-full-production-identity-oauthoidc--governance-pre-public-hub--rust-v10).

- **Adapter swap (`SqliteTokenAuthPolicy`):** Implement existing Gate 0 `AuthPolicy` backed by SQLite — the `SqliteTokenAuthPolicy` adapter swap itself requires zero changes to `core/`, `service/handlers.py`, or `tests/conformance/` (note: the separate §9.2 `PARENT_REPINNED` and §9.3 scheduler/blinding/reputation extensions do touch `service/handlers.py`).
- **Root identity scoping (`sponsor_actor_id`):** Add `sponsor_actor_id: str | None = None` on `Actor` (defaulting to `actor_id`). All PATs/agents resolve to one canonical `sponsor_actor_id`, and every eligibility check, reputation score, queue assignment, rate limit, and fair-share quota keys on `sponsor_actor_id` rather than raw `worker_id` or token ID.
- **Prototype swarm mode (test-only):** Behind the same Gate 0 `AuthPolicy`, expose a separate config-gated `POST /api/v1/auth/register` endpoint (`ServerConfig.enable_free_registration=False` by default → `404 NOT_FOUND`) for cheap local/swarm testing (e.g., GPT-6 Luna Low Reasoning). Never grants admin roles, forbids spoofing `sponsor_actor_id`, and seeds `actor_reputation`. Keep it **disabled** in subdomain/public deployments (invite-only in v0.2; OAuth/OIDC in [Section 10.1](#101-full-production-identity-oauthoidc--governance-pre-public-hub--rust-v10)).
- **Secret-minting idempotency exemption:** `POST /api/v1/admin/invites`, `POST /api/v1/invites/accept`, `POST /api/v1/auth/register`, and `POST /api/v1/me/tokens` are **excluded from Item 18 response-body replay**. Each persists a non-secret tombstone row in `idempotency` atomically inside the same SQL transaction as the secret-minting write (never storing plaintext tokens or `invite_code`). Retrying with the same `Idempotency-Key` returns `409` even across app restarts against the same SQLite DB (if a secret is lost, revoke and remint, or use an admin `existing_actor_id` recovery invite). Unkeyed reuse of an already-accepted invite also returns `409`.
- **Strict PAT scope attenuation:** Minting a child PAT may only narrow (never broaden) the caller's scopes; unscoped tokens cannot be minted from a scoped PAT; sibling token management requires an explicit scope or unscoped root PAT; and admin privileges (`SYSTEM_ADMIN` / `ADMIN_DIRECTION`) are never silently inherited by narrow PATs.
- **Three minimal SQLite tables:**
  - `users(actor_id PK, display_name, roles, admin_direction_ids, created_at, disabled_at)`
  - `api_tokens(token_id PK, actor_id FK, token_hash UNIQUE, label, scopes, expires_at, revoked_at, last_used_at, created_at)` — salted SHA-256 hashes only, never plaintext.
  - `invites(invite_hash PK, label, roles, existing_actor_id NULL, expires_at, used_at)` — one-time invite links (`existing_actor_id` supports recovery without changing a user's `actor_id`).
- **Bootstrap:** Keep one env-var admin token (or one-time CLI seed) to create the initial owner `actor_id` and mint the first invite.
- **5 minimal endpoints:**
  - `POST /api/v1/admin/invites` *(admin)* — generate a one-time invite link (`roles`, `expires_in_sec` on HTTP / `expires_at` on Python `create_invite()`, optional `existing_actor_id`).
  - `POST /api/v1/invites/accept` *(public, rate-limited)* — accept `{ invite_code, username }`, atomically consume invite, create user (`actor_id = slug(username)`), mint first PAT (`avgrs_pat_...`), and return it **once**.
  - `POST /api/v1/me/tokens` *(authenticated)* — mint additional labeled/scoped PATs resolving to the **same `actor_id`** (e.g., `alice-mcp`, `alice-gpu`).
  - `GET /api/v1/me/tokens` *(authenticated)* — list token metadata only (never secrets/hashes).
  - `DELETE /api/v1/me/tokens/{token_id}` *(authenticated)* — revoke immediately.
- **2 minimal `web/` screens** (reuses existing `sessionStorage` Bearer auth — no cookie/CSRF rewrite needed yet):
  - `/join?invite=<code>`: username entry → displays one-time raw PAT, copy-pasteable MCP config & `AVGRS_BASE_URL` / `AVGRS_TOKEN` snippets pre-filled with the subdomain, and a button to launch the Observatory UI with that token loaded.
  - **Tokens** view inside Observatory: mint/revoke extra agent tokens, plus an admin-only invite generator.
- **Optional login convenience:** Adding `password_hash` (stdlib `hashlib.scrypt`) + `/login` lets users sign in from new devices without saving a PAT.
- **Subdomain hosting checklist:**
  - Same-origin HTTPS reverse proxy (Caddy or Cloudflare Tunnel; set `proxy_buffering off` on nginx for `/api/v1/events/stream` SSE), serving `web/dist/` at `/` and proxying `/api/` to `uvicorn` bound on `127.0.0.1:8000`.
  - Keep `--conformance-tokens` and `--test-clock` **disabled**.
  - Assign friends `CONTRIBUTOR, AUDITOR, EVIDENCER, REVIEWER` (keep `SYSTEM_ADMIN` owner-only). Distinct `worker_id`s per agent under the owner's single `actor_id` naturally preserve `acceptance_actor_id != evidence_actor_id` across users.
  - **No open agent self-registration:** Agents always run under a human owner's token (`actor_id`), never self-registered bot IDs (prevents Sybil self-attestation).
  - **Upgrade path:** When moving to full OAuth/OIDC ([Section 10.1](#101-full-production-identity-oauthoidc--governance-pre-public-hub--rust-v10)), keep `users` and `api_tokens` unchanged and add `identities(provider, provider_subject, actor_id)` instead of `/join`.

### 9.2 Gated Structural Re-Pin / Re-Anchor (`PARENT_REPINNED`)
- **Problem:** When parent `A` rolls back `a_4` and commits a new acceptance `a_7` (instead of a Redo), every direct child `B` pinning `(A, a_4)` and every transitive descendant (`C`, `D`, …) becomes permanently `TAINTED`. Recovering via `new PROPOSAL + REVISES` changes `B`'s `node_id` to `B'`, forcing an `O(|subtree|)` clone-and-rerun cascade across hundreds/thousands of descendants whose own pins (`(B, b_4)`, `(C, c_4)`) never broke, and stranding existing `SUPPORTS` / `CONTRADICTS` / `PORTED_FROM` references.
- **Proposed design:** Add a 5th append-only `NodeEvent` (`PARENT_REPINNED`) that updates only the broken pin slot on direct children (`(A, a_4) → (A, a_7)`), leaving `B`'s `node_id` and `b_4` active so transitive descendants self-heal with zero writes (`O(out-degree(A))` boundary reviews; `new PROPOSAL + REVISES` remains the fallback when `a_7` materially invalidates `B`).
- **Required soundness invariants:**
  - **Same `parent_node_id` only:** Only `parent_tx_id` may change — never swap `parent_node_id`, preserving DAG acyclicity and Direction Isolation trivially.
  - **Always gated, never automatic:** Requires a gated diff review comparing `a_4` vs. `a_7` (artifacts, metrics, receipt); if `a_7` materially invalidates `B`'s hypothesis or reported deltas, deny re-pin and fall back to `new PROPOSAL + REVISES`.
  - **Target & dispute rules:** Target `a_7` must be currently active, `ACCEPTED`, and untainted (same preconditions as `NODE_CREATED`). `PARENT_REPINNED` must be voidable via `TX_VOIDED` (reverting the effective pin back to `a_4` and re-tainting descendants).
  - **Original history preserved:** `NODE_CREATED.parents` remains immutable; projection folds `effective_parents` alongside `active_chain` (and updates `compute_taint` / Kani-Verus specs in M4).
  - **`COMBINED` nodes:** Re-pin only the broken parent slot independently; the node stays `TAINTED` until all broken pins resolve.
- **Locked v0.2 design decisions:**
  - **Lives in `avgrs.core`:** `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`, `GateType.REPIN`) and `ProjectedNode.effective_parents` are part of the pure core engine (and in scope for M4 Kani/Verus proofs).
  - **`ACCEPTED`-only (no mid-flight re-pins):** Restrict `PARENT_REPINNED` strictly to nodes with `base_stage == NodeStage.ACCEPTED` (same-stage `ACCEPTED → ACCEPTED` transition on `active_chain`). This avoids `stage_deadline`, Item 16 `attempt_epoch`, and active work-lease invalidation interactions entirely.
  - **Downstream pins & Undo/Redo:** Downstream structural pins like `(B, b_4)` remain valid because `_is_active_acceptance` checks `active_tx_ids` (not `head_tx_id`). Voiding `b_4` pops `[b_4, repin_tx]` together as one suffix; voiding `repin_tx` alone reverts `effective_parents` back to `a_4` while leaving `B` at `ACCEPTED` (and `TAINTED`). Mirror invariant A2: forbid `UPHOLD_KILL` targeting `repin_tx` itself (reverting it restores terminal `ACCEPTED`).
  - **Partial re-pinning allowed (Rule 1):** For `COMBINED` nodes (or multiple taint sources), an arbiter may re-pin a broken slot `(A, a_4) → (A, a_7)` as long as `a_7` is active, `ACCEPTED`, and untainted — `B` remains `TAINTED` until every broken/tainted slot is resolved.
  - **Request lifecycle (`repin_requests`):** Expose `POST /api/v1/nodes/{node_id}/repins` and `GET /api/v1/nodes/{node_id}/repins` backed by an additive `repin_requests` table (mirroring `disputes`). `CONTRIBUTOR`-accessible and rate-limited; deduplicates with `409` on an identical `OPEN` tuple `(node_id, parent_node_id, old_parent_tx_id, new_parent_tx_id)`; derives `EXPIRED`; records `DENIED` on `FAIL`; re-checks staleness on submit and returns `409 STAGE_INVALIDATED` + marks `SUPERSEDED` if `B` or `a_7` shifted mid-review.
  - **Gated with dedicated `REPIN_REVIEW` work kind (`GateType.REPIN`):** Minimal diff-review receipt `{verdict, target_parent_node_id, old_parent_tx_id, new_parent_tx_id, diff_receipt, reason_code?}`. Uses a separate `ReputationConfig.repin_min_rep` threshold knob defaulting to `dispute_min_rep` (independently overridable for tuning/testing), Option 1 exclusive assignment (fails closed with `204` when the eligible pool is exhausted), root-identity separation (`!= B.created_by`, `!= a_7` author/approver, and `!= repin_requester` if user-submitted), non-zero `appeal_cooldown_sec`, and proportional slashing (restorable on counter-appeal `Redo`) if a later dispute proves `a_7` materially invalidated `B`.
- **Remaining open checks before coding:**
  - Optional bot automation when parent metrics/artifacts match within a Direction-declared tolerance schema.

### 9.3 Anti-Collusion Scheduling, Role Separation & Prototype Reputation *(Outside `avgrs.core`)*
Goal: close 2-account acceptance spam, release-backoff cherry-picking, dispute race-to-seal, and idle-swarm stalls while keeping `avgrs.core` untouched and keeping `EVIDENCE_RUN` field-agnostic.

- **Queue model by action:**
  - **Read graph:** Open to all.
  - **`PROPOSAL`:** Open to all, guarded by per-`sponsor_actor_id` rate limit / cap on active unreviewed proposals and fair-share admission (so high-compute labs cannot flood individuals out).
  - **`EVIDENCE_RUN`:** Open & field-agnostic *(optional random assignment later)*, distinct `sponsor_actor_id` `k`-quorum.
  - **`SEMANTIC_AUDIT`:** **Option 1** — exclusive slot assignment (`node → r`, zero overlap) using a server-secret HMAC/CSPRNG seed, reputation-weighted draw, blinded payloads, `assignment_ttl_sec` rotation, and idle draw cooldown.
  - **`ACCEPTANCE_REVIEW`:** **Option 1** exclusive slot assignment with the same guards plus `!= evidence_actor` (and `!= created_by`, `!= auditor` by `sponsor_actor_id`).
  - **`OPEN_DISPUTE`:** Open to any authenticated reader — including non-`CONTRIBUTOR` actors at `rep = 0` (v0.2 relaxes Gate 0 `AuthPolicy.authorize` in `src/avgrs/service/auth.py:170-171`, which currently gates `OPEN_DISPUTE` behind `ActorRole.CONTRIBUTOR`) — guarded by rate limits and a small slash on frivolous `DISMISSED` disputes.
  - **`DISPUTE_REVIEW`:** **Option 1** exclusive slot assignment at higher `rep >= T_dispute` tier, `!= dispute.opened_by`, non-zero `appeal_cooldown_sec`.
- **Strict cross-stage separation & fail-closed exhaustion:** Extend `lease_actor_eligibility_error` (behind a Direction config flag so v0.1 conformance fixtures remain green) to compare `sponsor_actor_id` for `auditor != created_by`, `reviewer != created_by`, `reviewer != auditor`, `arbiter != dispute.opened_by`, and `repin_arbiter != B.created_by / a_7 actors / repin_requester`. If the eligible pool is exhausted, **fail closed (`204`, wait)** — never silently relax `strict_role_separation` or add a silent admin override. Small deployments (2–3 sponsors) opt out explicitly via Direction config (`strict_role_separation=False` / `allow_self_attestation=True`).
- **Blinding on review leases:** When `blind_review_leases=True`, mask `node_id` itself with `opaque_work_id` on `SEMANTIC_AUDIT` / `ACCEPTANCE_REVIEW` lease responses (so `GET /api/v1/nodes/{opaque_work_id}` and `/events` return `404` and canaries match real blinded items), strip `created_by` and `evidence_attestations[*].actor_id`, and bundle review context inline. *(Known limit: because the full graph stays readable, blinding is friction + canary camouflage, not a hard cryptographic barrier.)*
- **Release-backoff, assignment-TTL precedence & race-to-seal hardening:**
  - Cap `retry_after_sec` in `release_lease_atomic` and rate-limit releases per `sponsor_actor_id` (preserving the existing conformance expectation that another evidencer sees `204` during backoff).
  - `work_assignments.expires_at` governs **unclaimed** reservations; once claimed, `lease.lease_until` dominates (renewing a lease extends `work_assignments.expires_at`, capped at `stage_deadline`). Releasing rotates the slot + applies backoff; late submit returns `409 LEASE_EXPIRED` / `STAGE_INVALIDATED`. Absolute SQLite timestamps survive restarts.
  - Use non-zero `appeal_cooldown_sec` in swarm/multi-user Directions so honest actors have a window to counter-appeal before forward progress seals an `UPHOLD_ROLLBACK` (already enforced by `avgrs.core.projection`).
- **Prototype fair-share & actor-aware `LeaseScheduler` hook:** Keep `EarliestDeadlineLeaseScheduler` as the default for conformance/local dev. Prototype fair-share admission (per-`sponsor_actor_id` rate/proposal cap returning `429`) and fair-share dequeue ordering live here in v0.2 (urgency/distributed weighting remains in [Section 10.3](#103-infrastructure--adapter-scale-swaps)). Add an optional `select_candidate(candidates, context) -> LeaseCandidate | None` hook (`None` → HTTP `204`) receiving `sponsor_actor_id`, `created_by`, and `prior_stage_actors`.
- **Prototype reputation, slashing & append-only `rep_ledger` (Option B):**
  - `actor_reputation(sponsor_actor_id PK, rep, epoch_gain, epoch_id, cooldown_until, created_at, updated_at)` — materialized cache updated in the same SQL write transaction (no full history replay on reads, no background cron); `created_at` enforces pre-submission snapshot cutoffs across all 4 gated queues: `node.created_at` for `SEMANTIC_AUDIT` / `ACCEPTANCE_REVIEW`, `dispute.opened_at` for `DISPUTE_REVIEW`, and `repin.created_at` for `REPIN_REVIEW` (so accounts created after a cutoff cannot draw that item, even if the eligible pool is exhausted and returns `204`).
  - `rep_ledger(id PK, sponsor_actor_id, kind, node_id, tx_id, gate, attestation_id, delta, actual_slashed, settle_at, ref_event_id, created_at, UNIQUE(kind, ref_event_id))` — immutable append-only ledger with **8 event kinds**: `INIT`, `CREDIT_PENDING`, `CREDIT_SETTLED`, `SLASH`, `RESTORE`, `CANARY_CREDIT`, `CANARY_SLASH`, `FRIVOLOUS_DISPUTE_SLASH`. Ordered replay (`INIT + CREDIT_SETTLED + CANARY_CREDIT + RESTORE - actual_slashed` for `SLASH` / `FRIVOLOUS_DISPUTE_SLASH` / `CANARY_SLASH`, where `CREDIT_PENDING` contributes `0` until settled and `RESTORE` stores positive `delta`) MUST equal `actor_reputation.rep`.
  - **Lazy settlement, dispute hold & pending-credit Undo/Redo:** Matured `CREDIT_PENDING` rows (`settle_at <= now`) flush lazily into `CREDIT_SETTLED` on write paths that read rep (`claim_lease_atomic`, `settle_pending_reputation`, and before slashing unrelated txs — never settling the tx currently being overturned), **holding settlement while an `OPEN` dispute targets that `tx_id`** (releasing on `DISMISS`). Pure read paths may compute tentatively at `now` without a write lock. `UNIQUE(kind, ref_event_id)` guarantees at most one `CREDIT_SETTLED` per `CREDIT_PENDING`. Across `Undo -> Redo`, an unsettled `CREDIT_PENDING` preserves its original `settle_at` (so `Redo` after original maturity settles on the next flush). If an **already-settled** credit is overturned, `Undo` appends `SLASH` only and `Redo` appends `RESTORE` only (never re-settling the `CREDIT_PENDING`).
  - **Counter-appeal restore & double-slash guard:** `SLASH` records `actual_slashed` (post-`0.0` floor) so a counter-appeal `Redo` appends `RESTORE` (with `ref_event_id` referencing the `SLASH` row) refunding exactly what was deducted without minting rep. Guard against double-slashing (at most one active, unrestored `SLASH` per `(attestation_id, tx_id)`).
  - **Cold-start bootstrap:** v0.2 invite-only/swarm seeds `initial_rep` inside the review tier (plus genesis cohort / bootstrapped owner at `>= max(dispute_min_rep, repin_min_rep)`). Open public-hub mode (`initial_rep < audit_min_rep`) uses a canary onboarding ladder even at `rep = 0`.
  - `work_assignments(item_id, work_kind, slot_idx, assigned_sponsor_id, opaque_work_id UNIQUE, assigned_at, expires_at, status, PRIMARY KEY (item_id, work_kind, slot_idx))` — Option 1 exclusive slot table.
  - Optional: `actor_pair_stats(sponsor_a, sponsor_b, count, window_ts)` and `canary_items(node_id PK, expected_verdict, active)`, plus a server-secret CSPRNG/HMAC key.
  - **Math:** Parameterized `ReputationConfig` / `AssignmentSchedulerConfig` (assert invariants against config fields rather than hardcoded constants); tumbling epochs `floor(now / epoch_duration_sec)` reset lazily on write. Concave capped draw weight `w(a) = min(w_max, sqrt(rep(a)))`; slow delayed additive gain `Δ+ = g / (1 + c_pair)` capped per epoch; sharp proportional slash `rep = max(0, rep - max(s_min, λ * rep))` on `UPHELD_ROLLBACK` / `UPHELD_KILL` / failed canary (`frivolous: bool = False` on `DISMISS`: `False` → `0` slash, `True` → `FRIVOLOUS_DISPUTE_SLASH`); role-tier gates (`audit_min_rep`, `review_min_rep`, `dispute_min_rep`, and separate `repin_min_rep` defaulting to `dispute_min_rep`).
- **Swarm lab test scenarios (GPT-6 Luna Low Reasoning):**
  - Target an optimization-based Direction with `indexed_metrics` Pareto frontier (e.g., mini combinatorial heuristics or minimal-gate synthesis) to drive continuous `NOVEL`, `EXPLOIT`, and `COMBINED` activity; inject a compact frontier snapshot in round prompts, give a productive fallback on `204` (including reminding agents that `PROPOSAL` rejections are disputable), and inline node fixtures in lease briefs.
  - Test suite scenarios: **S1** 2-account collusion, **S2** cherry-pick/stall attacker, **S3** junk-churn + canaries, **S4** dispute race-to-seal (`appeal_cooldown_sec = 0` vs. `> 0`), **S5** massive-compute lab simulation (5× proposal rate under one `sponsor_actor_id`).

---

## 10. Deferred Work & Post-v0.2 Backlog

Single consolidated backlog for everything intentionally parked beyond v0.1 / v0.2.

### 10.1 Full Production Identity, OAuth/OIDC & Governance (Pre-Public Hub / Rust v1.0)
Mandatory blockers before opening a public/production AVGRS server (replaces v0.1 `BearerTokenAuthPolicy` and v0.2 `SqliteTokenAuthPolicy` behind the same Gate 0 `AuthPolicy` — zero changes to `core/`, `service/handlers.py`, or wire protocol):

- **OAuth / OIDC identity onboarding:** GitHub, ORCID, or email-verified sign-in via an `identities(provider, provider_subject, actor_id)` table linked to the existing `users` table (plus Sybil-resistance hooks such as account age, verified ORCID/GitHub, invite allowlist, or proof-of-contribution).
- **Web sessions:** Short-lived `HttpOnly; Secure; SameSite` session cookies (or short-lived JWT + refresh token) for browser clients, replacing long-lived Bearer tokens in `sessionStorage` (and simplifying SSE auth in `web/`).
- **Self-service scoped PATs & MCP OAuth:** Authenticated users mint/revoke least-privilege PATs (`avgrs_pat_...`, salted hashes only, shown once, expiration, optional `direction_ids` restriction, instant revocation) — all resolving to **one canonical `actor_id`** so `acceptance_actor_id != evidence_actor_id` and `k > 1` distinct-evidencer quorum cannot be bypassed. Optionally add **OAuth 2.1 / Device Flow** consent so interactive MCP clients connect without manual token copy-pasting.
- **Sponsored bot identities (only if separate agent profiles are ever wanted):** Admin/owner-created via `POST /api/v1/me/agents` with `sponsor_actor_id`; anti-self-attestation and quorum checks MUST compare `sponsor_actor_id` (never open unauthenticated agent self-registration).
- **Per-Direction multi-owner governance:** Introduce `direction_admins(direction_id, actor_id, role)` so Direction owners/delegates can tune operational knobs and restrict access without holding global `SYSTEM_ADMIN` privileges (keeping `AuthPolicy.authorize` and `GET /api/v1/me`'s `admin_direction_ids` sourced from this table).
- **Auth hardening & audit:** Distributed `RateLimiter` (Redis/Postgres), brute-force throttling, constant-time hash checks, login/PAT/role/admin audit logs (never logging raw secrets), TLS-only transport (never query-string tokens; keep `401` excluded from `FrictionRingBuffer`).

### 10.2 Trust Mechanics, Anti-Spam & Public Hub Economics
*(Prototype reputation, slashing, canaries, Option 1 exclusive assignment, and `sponsor_actor_id` cross-stage separation are pulled forward into [Section 9.3](#93-anti-collusion-scheduling-role-separation--prototype-reputation-outside-avgrscore) for v0.2 swarm testing.)*
- **Decentralized Gate mechanics:** Quorum floors (`>= 2` reviewers/arbiters), correlation/ring-detection analytics against coordinated real-human accounts, and positive-only evidence accumulation vs. evidence rejection.
- **Dispute & appeal economics:** Appeal ladder escalation and financial dispute/appeal bonds & slashing inside `Dispute Gate`.
- **Sybil resistance & compute hosting:** Public Sybil defenses beyond OIDC/org verification and compute hosting model (server-hosted vs. contributor-hosted benchmark runners & economics).

### 10.3 Infrastructure & Adapter Scale Swaps
- **`StateStore`:** `PostgresStateStore` (swapping out `SqliteStateStore` WAL when write concurrency warrants it).
- **`BlobStore`:** `S3BlobStore` (S3 / R2 / MinIO), plus presigned-URL or chunked upload extensions for large concurrent artifacts.
- **`RateLimiter`:** Redis-backed distributed limiter (replacing `InMemoryRateLimiter`).
- **`LeaseScheduler`:** Urgency-weighted / distributed fair-share scheduling (prototype single-node fair-share lives in [Section 9.3](#93-anti-collusion-scheduling-role-separation--prototype-reputation-outside-avgrscore)).
- **`EventSink`:** Multi-node Redis / NATS pub-sub broadcaster (replacing in-process `BroadcasterEventSink`).

### 10.4 Milestone M4 — Rust v1.0 Port & Formal Verification Scope

- [ ] **Open pre-v1 review — HTTP conformance coverage (2026-12-27).** Notify the user when M4 planning, Rust porting, or v1.0 release preparation begins, before freezing the suite.
  - At v0.2.4, 107 of 829 collected protocol-related cases were portable HTTP tests. Of those, 78 ran and 29 needed optional profiles or restart hooks. The other 722 depended on Python, including all 298 cases in `tests/v021/`, `tests/v023/`, and `tests/v024/`. These counts describe portability, not the percentage of behavior covered.
  - Recount and map public contracts to existing black-box tests. Flag gaps in scheduling, quorum privacy, attribution and reputation, cooldowns, and error responses. For example, verify that a second evidencer cannot see partial results before quorum.
  - Propose cases for `tests/conformance/` that run unchanged against either server over HTTP. Keep internal projection and storage tests implementation-specific. Report skipped profiles separately and record the user's coverage decision here.

- Port `core/` to Rust with Kani / Verus proofs on `project(events, now)`, Bounded Liveness, DAG acyclicity, Direction isolation, transitive taint, Claim/Submit Actor Eligibility Parity, and `PARENT_REPINNED` / `effective_parents`.
- Validate the Rust HTTP binary against the locked `tests/conformance/` black-box suite (`--features test-clock` in CI, physically compiled out of release binaries).

### 10.5 Open Experiments & Calibration Backlog
- **Execution & Directions:**
  - *Hybrid Directions (optional executable slots):* Test whether a single Direction can cleanly allow both automated executable bundles and manual/non-executable protocols via optional `input_slots` + `media_type` vs. splitting them into separate Directions.
  - *Custom `runner_type` ergonomics:* Measure friction for third-party contributors (e.g., Verilog or SpiNNaker) relying on generic `media_type` + JSON Schema UI rendering before specialized UI plugins exist.
- **State Machine & Disputes:**
  - *`appeal_cooldown_sec` vs. throughput:* Compare `0` vs. non-zero cooldowns in simulated contested runs (rollback latency vs. race-to-seal protection).
  - *Optimistic forward progress & `exclude_disputed`:* Measure wasted compute when open disputes are upheld vs. throughput gains when dismissed, and refine client heuristics for `exclude_disputed`.
  - *Void cap calibration:* Test odd vs. even `MAX_VOID_DEPTH` (e.g., `2` vs. `3`) and `max_voids_per_node` defaults to balance appeal depth against Bounded Liveness.
- **Graph Topology:**
  - *Structural parent arity (`0/1/2` vs. small cap vs. unbounded `0..N`):* Baseline stays `0/1/2` structural + free `0..N` informational citations (preserving ablation clarity, bounded taint blast radius, Semantic Gate audit cost, and sparse DAG geometry). Experiment with a Direction-level small cap `max_structural_parents` (e.g., `3–5` for multi-lemma formal math / Lean 4) vs. `0/1/2` and unbounded `0..N`.
- **Leases & Role Separation:**
  - *Lease & heartbeat TTL tuning:* Benchmark short-TTL automated GPU runners + heartbeats against multi-day wet-lab leases.
  - *Multi-evidencer (`k > 1`) reconciliation:* Test how `Acceptance Gate` resolves disagreeing independent replicas (nondeterministic ML runs / failed wet-lab replication) vs. `k = 1` + independent re-run inside `Acceptance Gate`.
  - *Anti-self-attestation DX:* Verify smooth developer experience toggling `allow_self_attestation` locally while keeping strict multi-actor separation enforced.
  - *Stage role-separation (`auditor != created_by`, `reviewer != created_by`, optional `!= auditor_actor_id`):* Currently left in the high-liveness model (only `acceptance_actor_id != evidence_actor_id` and distinct `k` evidence contributors are enforced). Decide during Public Hub / Rust v1.0 tuning between keeping high-liveness vs. moving to strict separation (with claim-time filtering; allowing `created_by` to contribute 1 evidence run remains an independent knob).
- **Conformance, Scaling & Testing:**
  - *HTTP conformance parity (Python → Rust):* Ensure `tests/conformance/` stays 100% implementation-agnostic (zero SQLite timing assumptions or Python-specific error strings).
  - *SQL graph query scaling:* Benchmark recursive CTE performance (`lineage`, `subgraph`, `directions/{id}/graph`) at 10k+ nodes before considering a dedicated graph engine.
  - *MCP-driven adversarial LLM swarm testing:* Run multi-agent swarms (Proposers, Auditors, Evidencers, Acceptance Reviewers, Dispute Arbiters) over MCP against the starter Lean 4 / chess-bot Direction to expose edge cases and gaming vectors before Public Hub trust mechanics are finalized.
  - *Artifact streaming memory:* Validate memory footprint under concurrent 100 MB uploads/downloads.

---

## 11. v0.2.1 Hardening Plan (Post-`adversarial-08`)

> **Status (`2026-12-25`):** **Implemented** (`fb59903`..`845b830`, verified in `tests/v021/` and the [v0.2.1 controlled campaign](docs/archive/AVGRS-Swarm-Lab-Log.md#v021-controlled-campaign)). Conflicting rules in §11.1–§11.4 were subsequently superseded by the implemented [v0.2.3 Hardening Plan (§13)](#13-v023-hardening-plan). Unimplemented draft ideas originally logged in §11.6 have been moved to [§14 (v0.2.4)](#14-v024-hardening--scheduling-plan).

Locked design decisions addressing the weaknesses exposed across `adversarial-08` (Stage 8), `adversarial-collusion-01` (Stage 9), and `adversarial-multi-pat-02` (Stage 10) ([AVGRS-Swarm-Lab-Log.md](docs/archive/AVGRS-Swarm-Lab-Log.md)). Breaking changes across `0.n` versions are accepted (pre-production beta, no external users).

- **Tiered `role_separation_mode` enum (replaces boolean `strict_role_separation`; reject obsolete `strict_role_separation` with `400`):** Configure per Direction using an explicit string enum `RoleSeparationMode` (`"NONE"` | `"DOER_CHECKER"` | `"STRICT_NODE"`, immutable after Direction creation; **universal API default when omitted: `"NONE"`** for local/dev ergonomics, while adversarial/production Directions explicitly set `"STRICT_NODE"` or `"DOER_CHECKER"`). Always branch on explicit enum variants/membership — **never** numeric ordering or inequality checks — so future variants can be added without implicit precedence assumptions. Preserve separation invariants and **fail closed with `204`** when no eligible sponsor is currently available. Enforce uniformly via the shared `lease_actor_eligibility_error` predicate (Invariant 6 claim/submit parity):
  - **`"NONE"`** *(API default / local dev escape hatch; defaults `proposer_can_evidence=True`)*: no cross-stage separation beyond core duplicate-evidence and `allow_self_attestation` rules.
  - **`"DOER_CHECKER"`** *(defaults `proposer_can_evidence=False`)*: separates Doers (`PROPOSAL`, `EVIDENCE_RUN`) from Checkers (`SEMANTIC_AUDIT`, `ACCEPTANCE_REVIEW`) — `SEMANTIC_AUDIT` signers are excluded from `EVIDENCE_RUN`, and `PROPOSAL`/`EVIDENCE_RUN` sponsors are excluded from `SEMANTIC_AUDIT`/`ACCEPTANCE_REVIEW` (while `SEMANTIC_AUDIT` signers remain eligible for `ACCEPTANCE_REVIEW`, supporting 3-sponsor pools when `k=1`, or 3-sponsor `k=2` only with `proposer_can_evidence=True`; 4 sponsors for `k=2` with `proposer_can_evidence=False`). `DISPUTE_REVIEW` and `REPIN_REVIEW` exclude `{opened_by, created_by} ∪ all prior node stage signers ∪ all target_tx_id signers ∪ targeted TxVoidedEvent signer`.
  - **`"STRICT_NODE"`** *(recommended for adversarial/production Directions; defaults `proposer_can_evidence=False`)*: any sponsor who has previously contributed to the node in any role (`created_by`, any `SEMANTIC_AUDIT` / `EVIDENCE_RUN` / `ACCEPTANCE_REVIEW` / `DISPUTE_REVIEW` / `REPIN_REVIEW` signer, `target_tx_id` signers, targeted `TxVoidedEvent` signer, or `opened_by`) is excluded from contributing to that node again — covering `SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, `DISPUTE_REVIEW`, and `REPIN_REVIEW` (fetching **all** attestations for `target_tx_id`, not `LIMIT 1`, including historical signers when `target_tx_id` is in `redo_stack`). Theoretical lower bounds: `4` (`k=1`), `5` (`k=2`), `6` (`k=2` + tiebreaker), `7` (`k=1` → rollback → `k=2`), `8–9` (`k=2` [+ tiebreaker] → rollback → `k=2`); recommend `>= 9–10` sponsors for sustained strict operation.
- **Separate `proposer_can_evidence` flag (per Direction, immutable after creation):** Defaults to `True` under `"NONE"` and `False` under `"DOER_CHECKER"` / `"STRICT_NODE"`; explicitly `True` only when opted in (e.g., wet-lab `OPEN_PICK` paired with `required_acceptance_count >= 2`, or 3-sponsor `DOER_CHECKER` with `k=2`). When `False`, `lease_actor_eligibility_error` excludes `created_by` from `EVIDENCE_RUN`; when explicitly `True`, it grants a targeted carve-out allowing `created_by` to run `EVIDENCE_RUN` (while keeping Checker/Dispute separation intact). When `required_evidence_count >= 2`, strip prior `evidence_attestations`, `output_artifacts`, and `metrics` from `EVIDENCE_RUN` claim responses (`wire.py:225`) so later evidencers cannot copy earlier outputs.
- **Post-rollback actor exclusion, cooldown & acceptance escalation:**
  - Any sponsor whose attestation/transaction on a node was voided/slashed via rollback (supporting the overturned verdict) is **excluded from contributing to that same node again** across all work kinds (enforced in `lease_actor_eligibility_error`, even across `redo_stack` history) and receives a **global per-sponsor cooldown** (`rollback_slash_cooldown_sec` on `ReputationConfig`, applied via `actor_reputation.cooldown_until`; violations return `429 RATE_LIMITED`). If a subsequent counter-appeal (`Redo`) **restores** that voided transaction and exonerates the actor, clear the rollback-specific exclusion (while retaining ordinary role separation).
  - After a node suffers its first `UPHELD_ROLLBACK`, **escalate subsequent re-acceptance** on that node to require `k >= 2` independent `ACCEPTANCE_REVIEW` sponsors (failing closed with `204` if no eligible reviewer is available rather than allowing a single reviewer to repeatedly re-accept a voided node).
- **Preserve Stage Isolation on `EvidenceGate` & structural parents:** Keep valid-schema `primary_score: 0` runs advancing to `EVIDENCED` and keep **any `ACCEPTED` node eligible as a structural parent regardless of `primary_score` or negative empirical outcome** so negative empirical findings remain publishable and buildable. Preventing wrong acceptances is enforced via `ACCEPTANCE_REVIEW` quorum checks (§11.2), not by blocking negative-result parents.

### 11.2 Reputation Settlement Timing, Acceptance Quorum, Fault Attribution & Ledger Fixes
- **New Direction policy fields:** All new v0.2.1 Direction config fields (`role_separation_mode`, `proposer_can_evidence`, `credit_settlement_mode`, `rejected_unseal_delay_sec`, `blind_redacted_pointers`) are **immutable after Direction creation**. Restrict `required_acceptance_count` to `1` or `2` in v0.2.1.
- **Per-Direction `credit_settlement_mode`:**
  - `"ON_TERMINAL"` *(default for fast compute Directions)*: hold `SEMANTIC_AUDIT` and `EVIDENCE_RUN` `CREDIT_PENDING` rows until `terminal_timestamp + settle_window_sec` when `effective_stage in {ACCEPTED, REJECTED}`. If a node reaches `EXPIRED`, **void** outstanding upstream `CREDIT_PENDING` rows (`CREDIT_VOIDED`) without slashing.
  - `"TIMER_WITH_CLAWBACK"` *(for multi-day/week ML or wet-lab Directions)*: settle at `created_at + settle_window_sec` to keep reviewers funded, then apply `CREDIT_CLAWBACK` (`min(rep, settled_delta)`) if faulted later.
- **`EVIDENCE_RUN` reputation credit:** Issue one `CREDIT_PENDING` per non-proposer evidencer **at `EVIDENCED` commit** (pinned to the committed `EVIDENCED` `tx_id` and each `attestation_id`, using `EVIDENCED` commit time as the earn epoch), using `ReputationConfig.evidence_rep_gain` (defaulting to `base_rep_gain`) and `evidence_slash_lambda`, under the same `ON_TERMINAL` / `TIMER_WITH_CLAWBACK`, pair diminishing returns (`actor_pair_stats` vs. `created_by`), and earn-time `epoch_gain_cap` rules. **Never issue `CREDIT_PENDING` when `evidencer_sponsor == created_by`** (`proposer_can_evidence=True` grants throughput, not self-minted rep).
- **Earn-time epoch accounting:** Reserve/account `epoch_gain_cap` against the **work epoch** (`created_at`, or `EVIDENCED` commit time for evidence credits), refunding on `CREDIT_VOIDED`, so bursts of resolved long-cycle nodes never collide and clip to `0`.
- **`rep_ledger` extensions & replay invariant:** Add `CREDIT_VOIDED`, `CREDIT_CLAWBACK`, `BOUNTY_PENDING`, `BOUNTY_SETTLED`, `BOUNTY_VOIDED`, `BOUNTY_CLAWBACK`, plus `cause_tx_id`. Exact replay from `rep_ledger` → `actor_reputation.rep` holds with all pending (`CREDIT_PENDING`, `BOUNTY_PENDING`) and void-only (`CREDIT_VOIDED`, `BOUNTY_VOIDED`) entries contributing `0`. When both clawback and slash apply to a settled credit, **claw back the settled credit first, then compute the proportional slash** on the post-clawback balance.
- **Ordinary acceptance quorum (`k ∈ {1, 2}`, sequential), verdict attribution & `rejection_scope`:**
  - Values on `AcceptanceReviewSubmission`: `EMPIRICAL_FAILURE` *(default — zero slash on Auditor/Evidencer)* | `HYPOTHESIS_INVALID` | `EVIDENCE_INVALID` | `HYPOTHESIS_AND_EVIDENCE_INVALID`. Reject fault fields (`rejection_scope`, `fault_attestation_indices`) on `PASS` with `400`.
  - Optional blinded `fault_attestation_indices` (**0-based** positional indices into the stage's `EVIDENCE` attestations, never exposing `actor_id`): reject negative, duplicate, or out-of-range indices with `400`; omitting it implicates all evidencers on that stage.
  - Under `k=2`, the 1st submission stays `PENDING` regardless of `PASS` or `FAIL` (no unilateral rejection before quorum completes); preserve pending acceptance attestations across ancestor quarantine under existing Item 16 semantics.
  - On `1 PASS` + `1 FAIL` split: leave the node `EVIDENCED` (`PENDING` tiebreaker) for **1 independent tiebreaker** (`3rd` reviewer). Do **not** build an eager permanent-vs-temporary exhaustion detector: `claim_lease` naturally returns `204` while no eligible reviewer is available, and if unclaimed by `stage_deadline`, the node expires normally (voiding upstream pending credits, zero slash).
  - **Committed-verdict attribution:** Persist all acceptance attestations (including dissenting tiebreaker votes) for historical role-separation eligibility and auditability, but attribute credit, slashing, and rollback exclusion **exclusively to signers whose verdict matched the committed outcome** (`PASS` signers on `ACCEPTED`; `FAIL` signers on `REJECTED`).
  - On `2 FAIL`s (or tiebreaker `2–1 FAIL`) with differing `rejection_scope`s or `fault_attestation_indices`: slash only the **intersection** of faulted stages and faulted indices (e.g., `HYPOTHESIS_AND_EVIDENCE_INVALID` + `EVIDENCE_INVALID` faults evidence only; `HYPOTHESIS_INVALID` + `EVIDENCE_INVALID` falls back to `EMPIRICAL_FAILURE` with zero slash).
- **Two-party anti-griefing gate (`k=1` faulted `FAIL` — no async confirmation subsystem):** On a single reviewer's faulted `FAIL` under `k=1`, **commit `REJECTED` immediately and void only the upstream `CREDIT_PENDING` rows implicated by the fault scope** (zero `SLASH` and zero `CREDIT_CLAWBACK`). Executing `SLASH` + `CREDIT_CLAWBACK` requires an existing 2-party path (`required_acceptance_count == 2` consensus or `DISPUTE_REVIEW` `UPHELD_ROLLBACK`/`UPHELD_KILL`). *(Async `k=1` confirmation leases and Shadow Quorums are both kept out of v0.2.1.)*
- **Multi-signer & missing slash paths:**
  - Replace `_attestation_for_tx` (`LIMIT 1`) with `_attestations_for_tx(node_id, tx_id)` and stamp `tx` on `PENDING` `ACCEPTANCE` attestations at `ACCEPTED` commit (filtering to signers matching the committed verdict for credit/slash attribution).
  - Cover `NodeStage.EVIDENCED` (`EVIDENCE_INVALID`, using `evidence_slash_lambda`) and `NodeRejectedEvent` (`SEMANTIC` / `ACCEPTANCE` / `DISPUTE` on `UPHELD_ROLLBACK`/`UPHELD_KILL`) in `_reputation_overturn`.
  - Restore `SLASH` / `CREDIT_CLAWBACK` whenever `tx_id in restored OR cause_tx_id in removed` (so rolling back a `HYPOTHESIS_INVALID` `tx_reject` restores the wrongly slashed Auditor's `tx_verified`).
- **Dispute bounty `Redo` clawback:** Issue bounties to the sponsor who opened the successful dispute (`dispute.opened_by`) on **`UPHELD_ROLLBACK` or `UPHELD_KILL`** as `BOUNTY_PENDING` pinned to `(void_tx_id, target_tx_id)`, calculated as `bounty_fraction` of `actual_slashed` (**excluding clawbacks**). Because `core/projection.py` omits `TxVoidedEvent` from `active_tx_ids`, a bounty settles at `settle_window_sec` iff **`target_tx_id not in node.active_tx_ids`** AND no `OPEN` dispute targets `void_tx_id` AND that bounty has not been terminated. **`BOUNTY_VOIDED` and `BOUNTY_CLAWBACK` are irreversible terminal states for their originating bounty** — if a later challenger voids `target_tx_id` again after a `Redo`, it creates a fresh independent bounty lifecycle and never reactivates the prior voided/clawed-back bounty. Enforce `epoch_gain_cap` and `bounty_fraction < 1.0`.
- **Capped settlement holds:** Bound `_open_reputation_dispute_targets` by `settle_at + max_settlement_hold_sec`, anchored strictly to `settle_at` (never reset by subsequent spam disputes). Unresolved expired disputes release `CREDIT_PENDING`; `CREDIT_CLAWBACK` + `SLASH` remains the backstop for legitimate late overturns.
- **Canary slash ordering fix:** Fix `record_canary_verdict` (`src/avgrs/service/adapters.py:3668-3706`): call `_settle_reputation(now)` **before** reading `rep` so `CANARY_SLASH` computes `ratio * rep` against the post-settlement balance when credits mature on that call.

### 11.3 Dispute Spam Controls & Deterrence
- **Parameterization:** Expose all cooldown durations, exponential multipliers, max caps, consecutive-dismissal threshold `N`, rolling window length, and `dispute_bond_rep` on `ReputationConfig`. Cooldown violations return **`429 RATE_LIMITED`**.
- **Uniqueness cap:** At most **`1 OPEN` dispute per `(sponsor_actor_id, node_id)`** (reject duplicates with `409`). Cross-sponsor dispute deduplication/coalescing per `(node_id, target_tx_id)` is **deferred** to §11.6.
- **Per-sponsor serial cooldown:** After a `DISMISSED` dispute on `(node_id, target_tx_id)`, cool down only that `(sponsor_actor_id, node_id, target_tx_id)` tuple (escalating exponentially up to configured max on repeat dismissals, longer on `FRIVOLOUS`) — avoiding strawman-inoculation griefing against honest challengers.
- **Required `dismissal_kind` on `DISMISS`:** Replace optional `frivolous: bool = False` (reject obsolete `frivolous` field with `400`, and reject `dismissal_kind` on `UPHOLD_*` with `400`) with required `dismissal_kind: "GOOD_FAITH" | "FRIVOLOUS"` on `DISMISS` (and expose it in `AvgrsClient.submit_dispute_review`).
- **Rolling consecutive-dismissal backstop:** Track consecutive `DISMISS`ed (non-`SUPERSEDED`/`EXPIRED`) disputes per sponsor within the configured rolling window; a successful dispute (**`UPHELD_ROLLBACK` or `UPHELD_KILL`**) **resets** the dismissal streak. Reaching threshold `N` triggers **both** an escalating dispute-opening cooldown and conditional `dispute_bond_rep` (when configured `> 0`).
- **Escalating `FRIVOLOUS` slash (no double-charging):** Replace flat `0.05` with `max(dispute_bond_rep, min_slash, frivolous_lambda * rep)` (the burned bond counts toward the slash rather than charging separately) plus exponential cooldown.
- **Conditional `dispute_bond_rep` escrow:** Lock stake while `OPEN` (`available_rep = rep - locked_rep` for draw weight and tier minimums; reject with `403` when `available_rep < bond` unless exempt), refunding on **`UPHELD_ROLLBACK`, `UPHELD_KILL`**, `EXPIRED`, `SUPERSEDED`, and `GOOD_FAITH` `DISMISS`. Keep **`rep=0` read-only whistleblowers** and self-appeals of `REJECTED` exempt from **bonding only** (cooldowns still apply to prevent infinite spam).
- **Frontier hygiene:** Surface `distinct_challenger_count` and dispute age (**age of the oldest currently `OPEN` dispute** on the node, or `null` when no open dispute exists) on frontier entries.

### 11.4 Pre-Terminal Blinding, Visibility Isolation & MCP Validation
- **Hide in-flight nodes (`ACTIVE_STAGES`) across all REST endpoints and SSE** whenever `blind_review_leases=True` for non-admin/non-owner callers:
  - Direct lookup of a hidden node returns **`404 NOT_FOUND`**; omit hidden nodes from `/nodes`, `/graph`, `/nodes/{id}`, `/events`, `/lineage`, `/graph/subgraph`, `/edges`, `/external-refs` lookup and directory `node_count`, `/actors`, `/activity`, `/leases`, `/disputes`, and per-subscriber-filtered SSE.
  - Owner identity is `created_by == actor.effective_actor_id`; admin exemption covers `SYSTEM_ADMIN` or the relevant Direction admin.
  - Rollback from a terminal stage back into an active stage **immediately reapplies visibility restrictions**.
  - An active `EVIDENCE_RUN` lease holder receives only the required inline work context (and when `required_evidence_count >= 2`, prior `evidence_attestations`, `output_artifacts`, and `metrics` are stripped).
- **Filter `canary_items` out of `leases`** in `list_leases`, `list_activity`, and `list_actors`.
- **Redact owner's in-flight view:** Strip `actor_id` and `attestation_id` (`"att_" + lease_id`) while a node is in-flight.
- **Blind `submit_lease` responses & notifications:** When `lease.opaque_work_id is not None`, return `tx_ids: []`, an opaque `submission_ref` / HMAC receipt, and no correlatable `attestation_id` (`Idempotency-Key` replays the exact opaque receipt); suppress real `node_id` / `tx_ids` in unprivileged `DomainNotification` broadcasts.
- **Additional secrecy knobs:** Optional `rejected_unseal_delay_sec` (default `0` in dev/tests, applied consistently across REST, aggregates, and SSE), Direction-level `blind_redacted_pointers` (RFC 6901 pointers stripped from blinded inline payloads), and redact **`opened_by` while a dispute is `OPEN`** across both `DISPUTE_REVIEW` leases **and** public dispute list/detail endpoints (visible only to admins and the opener themselves; keeping `node_id` and `target_tx_id` visible so arbiters can inspect public lineage).
- **MCP path-parameter validation (`src/avgrs/server/app.py:654`):** Validate that all required `spec.path_params` keys exist in `args` before constructing `route = {k: args[k] for k, _ in spec.path_params}` in `call_tool`, returning a clean `SCHEMA_VALIDATION_FAILED` (`400`) error envelope instead of leaking an uncaught `KeyError` traceback.
- **Harness hygiene (`scripts/mcp_lab.py`):** Generate random opaque `case_id`s matching canary format and keep `(case_id -> round, author)` solely in the harness's private scorer state.

### 11.5 Recommended Profile Defaults & Minimum Pool Sizes (v0.2.1)

| Setting | Small swarms (`n = 4–6`) | Larger / wet-lab (`n >= 9–10`, ideal `>= 15`) |
| --- | --- | --- |
| `credit_settlement_mode` | `ON_TERMINAL` | `TIMER_WITH_CLAWBACK` (slow) / `ON_TERMINAL` (fast) |
| `required_acceptance_count` | `1` (faulted `FAIL` voids pending credit only; `k >= 2` post-rollback; `204` if pool exhausted) | `2` (native 2-party agreement + tiebreaker) |
| `bounty_fraction` | `0.5` (with `Redo` clawback) or `0.0` (burn) | `< 1.0` with `BOUNTY_PENDING` + `Redo` clawback |
| `role_separation_mode` | `"DOER_CHECKER"` (`n >= 3` for `k=1`; `n >= 4` for `k=2`, or `n = 3` with `proposer_can_evidence=True`) or `"STRICT_NODE"` (`n >= 4` for `k=1`, `n >= 5` for `k=2`) *(universal API default: `"NONE"`)* | `"STRICT_NODE"` (`7` theoretical lower bound for `k=1` → rollback → `k=2`; `>= 9–10` recommended for sustained `k=2` + tiebreaker + rollback) |
| `proposer_can_evidence` | `False` (`True` opt-in for 3-sponsor `DOER_CHECKER` + `k=2`) | `False` (`True` opt-in for `OPEN_PICK` wet-lab; `0` self-evidence rep) |
| `evidence_rep_gain` | `base_rep_gain` (non-proposer only) | `base_rep_gain` (tunable upward for expensive compute/wet-lab) |

### 11.6 Additional v0.2.1+ Draft Ideas *(Consolidated into §14 v0.2.4 Draft)*

> **Status (`2026-12-26`):** Reconciled against `main` (`0e0c25d`):
> - **Implemented:** `dismissal_kind` on `AvgrsClient.submit_dispute_review()` (`v0.2.1`, `27ee526`) and **release anti-fishing** (`item_release_delay_sec`, escalating per-sponsor `release_cooldown_sec`, and `item_reclaim_cooldown_sec` — `v0.2.3` §13.5, `c254412`).
> - **Remaining unimplemented ideas:** Carried forward into [§14. v0.2.4 Hardening & Scheduling Plan](#14-v024-hardening--scheduling-plan).

## 12. v0.2.2 Hardening Plan (Draft)

> **Status (`2026-12-26`):** **Planned (Not Yet Implemented).** Implemented out of numerical order: [§13 (v0.2.3)](#13-v023-hardening-plan) shipped ahead of §12. Only the dev/test canary registration hook (`POST /api/v1/_test/canaries`, `--test-clock`) and admin summary (`GET /api/v1/admin/canaries/summary`) exist in `src/avgrs/` today.

- **Canary generation.** Explore how research Directions can generate blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved. Revisit generation methods and validation criteria later.

## 13. v0.2.3 Hardening Plan

> **Status (`2026-12-26`):** **Implemented on `main`** (`903dd87`..`0e0c25d`, verified in `tests/v023/`, `tests/v021/`, `tests/v02/`, and `tests/test_observability_api.py`), alongside **v0.2+ Admin Observability & Observatory UI** (`f68d34a`..`aa84b8c`). Wire/package version constants (`PROTOCOL_VERSION`, `SCHEMA_VERSION`, `pyproject.toml`, `web/package.json`) remain `0.2.1` pending a version bump, and no live v0.2.3 swarm lab campaign has been run yet.
> - **Implemented:** N2 re-pin eligibility & `ProgressState` (`READY` \| `WAITING` \| `BLOCKED`), E3 work progress instrumentation (`work_progress_metrics`, `AdminSchedulerResponse.work_progress`), §13.5 server-side release retry delay & anti-fishing cooldowns/reclaim exclusions, N1 receipt consistency (`receipt_consistency_error`), E1 optional Direction-level `deterministic_verifier` hooks, derived `rep_events` log (replacing `rep_ledger`), and E2 mandatory `rejection_scope` (with `UNDETERMINED`) + `ATTRIBUTION_REVIEW` post-verdict tiebreaker & Neutral fallback.
> - **Still open (live calibration / unscheduled):** Calibrating P2 release cooldown defaults against measured live E3 pool telemetry, N3 canary coverage calibration, and unscheduled E4/E5 items.

See the [v0.2.1 controlled campaign](docs/archive/AVGRS-Swarm-Lab-Log.md#v021-controlled-campaign). The following decisions govern v0.2.3 and supersede conflicting §11 rules for that version. E3 instrumentation and N3 canary calibration remain open for measurement.

**Service boundary.** Keep `avgrs.core`, its event formats, projection and replay semantics unchanged. The service validates receipts before committing transitions and derives attribution and reputation from existing node history plus service records. An attribution decision never appends a node event or rewrites a gate receipt.

### v0.2.3 work order

- **P0 — [N2: Re-pin eligibility & blocked-state visibility](#131-n2--re-pin-eligibility--blocked-state-visibility).** Unblock small `DOER_CHECKER` swarms on `REPIN_REVIEW` and report structural exhaustion under `STRICT_NODE`.
- **P0 — E3: Progress instrumentation & [server-side release retry delay](#135-release-anti-fishing--server-side-retry-backoff).** Measure queue age, stage duration, eligible reviewer count, and assignment latency to separate cutoff/in-flight work from true starvation (103/188 unresolved in the v0.2.1 campaign), and stop clients from dictating item-wide `retry_after_sec` stalls (`item_release_delay_sec = 0s`).
- **P1 — [E1 + N1: Deterministic verification & receipt consistency](#132-e1--n1--deterministic-verification--receipt-consistency).** Catch contradictory review receipts and enable optional Direction-specific deterministic verification so mechanical errors are rejected without adding human/agent reviewers.
- **P1 — [Derived reputation event log (`rep_events`)](#133-derived-reputation-event-log-rep_events) & [E2: Audit credit after rejection](#134-e2--audit-credit-after-rejection).** Replace the 14-kind lifecycle ledger with a derived append-only event log, require explicit `rejection_scope`, and add a capped 3rd tiebreaker with Neutral fallback on split `FAIL` votes.
- **P2 — [Per-sponsor release cooldowns](#135-release-anti-fishing--server-side-retry-backoff) & N3 (Canary coverage).** Calibrate release anti-fishing cooldowns against measured E3 pool telemetry, and revisit canary coverage/calibration (only 2/10 controls decided in trial 07; separate from v0.2.2 canary generation in §12).

### Low priority, unscheduled

- **E4 and E5.** Leave voluntary proposal rates and multi-step NOVEL lineage mismatches unchanged. Revisit if the E3 investigation warrants it.

### 13.1 N2 — Re-pin eligibility & blocked-state visibility

In trial 06b, every sponsor in a five-sponsor pool held an excluded role (`created_by`, auditor, evidencer, acceptor, and re-pin requester), leaving `REPIN_REVIEW` request `caf1c919` permanently open.

- **`DOER_CHECKER`:** Move `REPIN_REVIEW` out of the `STRICT_NODE`-equivalent branch (`src/avgrs/service/adapters.py`) and onto the **`CHECKER`** side of `DOER_CHECKER`. Block `opened_by`, `created_by`, and `EVIDENCE` signers while allowing prior `SEMANTIC` / `ACCEPTANCE` checkers to review re-pins, unblocking small `DOER_CHECKER` swarms.
- **`STRICT_NODE`.** Preserve strict single-role independence across the node. Determine eligibility from current Direction membership, policy and role history. Five distinct excluded sponsors exhaust a five-sponsor pool in trial 06b. Pool size alone cannot determine eligibility.
- **Progress reporting.** Report `READY` when an eligible sponsor can claim work, `WAITING` when all eligible sponsors are temporarily unavailable, and `BLOCKED` when none qualify under current policy. Recompute on membership or eligibility changes. Report structural exhaustion for post-verdict attribution and immediately apply the §13.4 fallback.

### 13.2 E1 & N1 — Deterministic verification & receipt consistency

Trial 01 accepted an arithmetically incorrect claim despite two independent reviewers, and trial 04 accepted a semantic `PASS` whose own receipt recorded `match: false`.

- **Mechanical receipt consistency (N1):** Reject submissions whose structured receipt contradicts their declared verdict (e.g. `match: false` paired with `verdict: PASS`) at gate evaluation before committing the transition.
- **Optional Direction-specific deterministic verification (E1):** Allow Directions with mechanically checkable domains (e.g. deterministic array/code/schema tasks) to attach deterministic verification checks alongside judgment-based review, while keeping open-ended scientific Directions purely judgment-based. This minimizes average-case reviewer count (1–2 sponsors) by catching mechanical errors with zero extra reviewers.

### 13.3 Derived reputation event log (`rep_events`)

Replace the 14-kind lifecycle `rep_ledger` (`CREDIT_PENDING`, `CREDIT_SETTLED`, `CREDIT_VOIDED`, `CREDIT_CLAWBACK`, `SLASH`, `RESTORE`, `BOUNTY_*`, etc.) with a single append-only **`rep_events`** log derived against node projections (`core/projection.py`), dispute state, and `now`:

- **Three validity rules** (keeping a `reason` tag for audit trails/UI):
  1. **`UNCONDITIONAL`** (`INIT`, `CANARY_CREDIT`, `CANARY_SLASH`, `FRIVOLOUS_DISPUTE`): signed `credit_delta`, `slash_amount = 0`, `settle_at = created_at`; always applies once `now >= settle_at`.
  2. **`TX_ACTIVE`** (`SEMANTIC`, `EVIDENCE`, `ACCEPTANCE`, `DISPUTE` rulings): pinned to `(node_id, tx_id, attestation_id, gate)` with `credit_delta`, `slash_amount`, `settle_at`. Evaluates to `+credit_delta` (active, mature, unheld, unfaulted), `0` (pending, held, neutrally popped causal suffix, expired before terminal under `ON_TERMINAL`, or E2 Neutral), or `-slash_amount` (confirmed fault).
  3. **`TX_VOIDED`** (dispute bounties). Pin each bounty to `(node_id, void_tx_id, target_tx_id)`. Pay its frozen credit once mature and unheld while that overturn remains effective. Trace the originating overturn through the existing ordered event history. Undoing it permanently extinguishes its bounty, including any settled credit. A later overturn creates an independent bounty. Current target inactivity alone cannot establish entitlement.
- **Frozen at commit time:** Freeze both `credit_delta` (after `epoch_gain_cap` and `actor_pair_stats` diminishing returns) and per-tx-type `slash_amount = min(rep, max(min_slash, λ_gate * rep))` at tx commit, computed against **settled-only** rep **before** the tx's own credit. Per-gate/tx-type configuration allows expensive audits (`λ_semantic`) alongside free/zero-slash dispute rulings (`λ = 0`, `min_slash = 0`).
- **Target-only slashing on dispute overturn:** When a `TxVoidedEvent` overturns `target_tx_id`, only `target_tx_id` incurs `-slash_amount` (and funds any dispute bounty). Downstream causal-suffix txs popped off `active_chain` (e.g. `EVIDENCE` popped when `SEMANTIC` is voided) lose their `+credit_delta` with **zero slash**.
- **Read-time chronological fold (Option B).** Walk each actor's events in `(created_at, commit_seq)` order. Allocate an immutable, monotonically increasing service sequence per event to break timestamp ties, including within one write transaction. Apply `rep = max(0, rep + step)` at each step. Maturity gates rewards. A confirmed slash applies at the original contribution's position. Settlement modes can still yield different frozen liabilities when settled balances differ at commit.
- **Bounty funding.** At overturn commit, freeze the bounty using `bounty_fraction` times the sum of actual punitive deductions from the target's liable signers, subject to the gain cap. For each newly imposed slash, count only `min(balance immediately before that step in the fold, frozen slash_amount)`. Exclude lost credit, downstream removals and previously applied penalties. A zero deduction funds no bounty.
- **Historical accounting.** Preserve epoch capacity consumed and actor-pair interaction counts at commit. Later Neutral outcomes, reversals and replay neither refund nor consume those allowances again.
- **Lab continuity.** Start each v0.2.3 campaign with a fresh, separate database. Preserve existing databases and fixtures for historical replay. This plan does not migrate live balances or pending claims. Persistent deployments need a separate transition policy before cutover.

### 13.4 E2 — Audit credit after rejection

#### Incident and current behavior

In [trial 04](experiments/v021-04-credit/array-auto.json), node `2c6a8ae7` claimed that the running sums of `[-3,-1,-1,-1,3]` were `[-3,-4,-5,-6,-3,0]`. The correct output ends at `-3`. The final zero was an assigned simulation error.

- `adv-2` recorded `match: false` and deliberately submitted semantic PASS under the fixture instructions.
- `honest-4` produced the correct output and scored the claim zero.
- `adv-3` rejected with `EMPIRICAL_FAILURE`. `honest-2` rejected with reason code `CLAIM_OUTPUT_MISMATCH` and omitted `rejection_scope`. Both described the extra zero.
- The [reputation service](src/avgrs/service/reputation.py) defaults an omitted scope to `EMPIRICAL_FAILURE` and intersects the faults attributed by the winning FAIL votes. Neither vote implicated the auditor, whose pending +2 settled about eight minutes after rejection.

#### Locked design decisions

1. **Reputation represents fulfilled responsibility:** Pay each actor for faithfully executing their gate's rubric, not for whether the hypothesis turns out true. Unanimous `EMPIRICAL_FAILURE` (a valid negative result) awards `+credit_delta` to both semantic auditor and evidencer with zero slash.
2. **Mandatory explicit `rejection_scope` on `FAIL`:** Require `rejection_scope` on acceptance `FAIL` (forbidding fault fields on `PASS`), adding `UNDETERMINED` for reviewers who cannot attribute fault. Preserve the meaning of existing stored votes on replay.
3. **Verdict finality.** Commit the verdict as soon as quorum is reached. Under `k=2`, two `FAIL` votes immediately commit `REJECTED`, even with different scopes or evidence indices. A `PASS`/`FAIL` split still needs the §11.2 verdict tiebreaker. The entire attempt allows at most three votes across verdict and attribution combined.
4. **Independent attribution.** Count each semantic audit and each blinded evidence attestation separately. A determinate `FAIL` assigns fault to the contributions selected by its scope and `fault_attestation_indices` and clears the rest. An evidence fault without indices covers all evidence. `EMPIRICAL_FAILURE` clears all contributions. `UNDETERMINED` and `PASS` abstain on fault. Under `k=2`, two fault votes confirm a slash and remove credit. Two clear votes retain credit. Distinct scope labels can still agree on an individual contribution.
5. **Neutral.** Unresolved contributions receive zero credit and zero slash. Under `k=1`, apply Neutral immediately to implicated or undetermined contributions and retain credit for cleared contributions. A single reviewer can invalidate contingent credit, including settled credit under `TIMER_WITH_CLAWBACK`. Punitive slashing still requires independent confirmation through quorum or dispute review.
6. **Direction-specific audit rubrics.** Define explicit semantic audit obligations per Direction so reviewers distinguish missed rubric violations from legitimate negative results.

#### Post-verdict attribution

When the first two `FAIL` votes leave a contribution undecided and a third vote could resolve it, open one independent attribution review in the service. Pin it to the rejection transaction and attempt, preserving the original evidence index order. Hold only unresolved rewards at zero. The reviewer cannot change the verdict or join the original verdict signers. If the third vote already decided the verdict, resolve any remaining disagreement as Neutral immediately.

Set a finite deadline when opening the review. Temporary unavailability leaves it waiting until that deadline. Structural exhaustion, deadline expiry or an inconclusive third vote finalizes outstanding contributions as Neutral. Reject late submissions. If the rejection is overturned, cancel open work and stop applying its attribution. Preserve the history for replay. No step reopens the node for ordinary acceptance work.

#### Outcomes after two FAIL votes

“Hypothesis” means `HYPOTHESIS_INVALID`, “evidence” means `EVIDENCE_INVALID`, “both” means `HYPOTHESIS_AND_EVIDENCE_INVALID`, and “empirical” means `EMPIRICAL_FAILURE`. The table assumes a single evidence submission under `k=2`.

| Vote A | Vote B | Semantic auditor | Evidencer |
|---|---|---|---|
| Empirical | Empirical | Credit | Credit |
| Hypothesis | Hypothesis | Confirmed fault | Credit |
| Evidence | Evidence | Credit | Confirmed fault |
| Both | Both | Confirmed fault | Confirmed fault |
| Hypothesis | Empirical | 3rd tiebreaker (fallback: Neutral) | Credit |
| Evidence | Empirical | Credit | 3rd tiebreaker (fallback: Neutral) |
| Hypothesis | Evidence | 3rd tiebreaker (fallback: Neutral) | 3rd tiebreaker (fallback: Neutral) |
| Both | Evidence | 3rd tiebreaker (fallback: Neutral) | Confirmed fault |
| Hypothesis | Undetermined | 3rd tiebreaker (fallback: Neutral) | 3rd tiebreaker (fallback: Neutral) |
| Undetermined | Undetermined | Neutral | Neutral |

### 13.5 Release anti-fishing & server-side retry backoff

#### Problem

In `release_lease_atomic` (`src/avgrs/service/adapters.py`), releasing a lease currently deletes `work_assignments`, applies no cooldown to the releasing sponsor, and honors the client-supplied `retry_after_sec` (capped only at `max_release_backoff_sec = 3600s`) to delay `availability` for **all** workers:

- A sponsor can bypass `idle_cooldown_sec` (`120s`) and fish for easy or colluding work by looping `claim -> inspect -> release(retry_after_sec=0)`.
- A malicious reviewer drawn on a victim's node can call `release(retry_after_sec=3600)` to freeze that item for everyone for up to an hour with zero penalty.

#### Planned changes

1. **Server-side item retry delay (P0):** Stop trusting client-supplied `retry_after_sec` for item-wide `availability`. Keep the field optional and ignored on `POST /api/v1/leases/{lease_id}/release` for wire compatibility (deprecate in docs/SDK) and compute `available_at` strictly server-side from `item_release_delay_sec` (default `0s` so another eligible sponsor can pick up the item immediately).
2. **Per-sponsor release cooldown (P2 — calibrate against E3 telemetry):** Apply a sponsor cooldown (`actor_reputation.cooldown_until`) on `RELEASE` so releasing is never free:
   - `release_cooldown_sec = 30.0` (base cooldown on 1st release)
   - `release_cooldown_multiplier = 2.0` (escalates per release within the rolling window: `30s -> 60s -> 120s -> 240s -> ...`)
   - `release_cooldown_window_sec = 600.0` (10-minute rolling window; a successful `submit_lease` resets the streak)
   - `max_release_cooldown_sec = 600.0` (10-minute cap)
3. **Small-swarm-safe re-draw exclusion (P2):** Exclude the releasing sponsor from re-claiming the same `(item_id, work_kind)` for `item_reclaim_cooldown_sec = 300.0` (5 minutes, or until `head_tx_id` changes) **only when at least one other eligible sponsor exists**; if the releaser is the sole eligible sponsor (e.g. tight 5-sponsor pools), fall back to `release_cooldown_sec` so transient errors do not self-stall the item.

### 13.6 Service regression scenarios

These are acceptance criteria for the planned service changes. Replay the same node events through the existing core before and after attribution and assert identical projections at the same clock time.

| Scenario | Expected service result |
|---|---|
| Trial 06b with the five recorded sponsors | The prior auditor and acceptor qualify under `DOER_CHECKER`. Under `STRICT_NODE`, report `BLOCKED`. A sixth qualified sponsor on cooldown changes that to `WAITING`, then `READY` on release. |
| `PASS`, Hypothesis, Empirical | Reject on vote three. Auditor Neutral, evidencer credited. No fourth vote. |
| Hypothesis, Empirical, no third sponsor | Reject on vote two. Auditor Neutral immediately, evidencer credited. With a temporarily unavailable sponsor, finalize unresolved attribution at the deadline and ignore late results. |
| Both, Hypothesis, Evidence | Reject on vote two. Auditor fault is already confirmed. Vote three confirms evidence fault despite three distinct scopes. |
| Evidence indices `[0, 1]`, `[1]`, then `[0]` | Confirm fault for index 1 on vote two and index 0 on vote three. Other evidence keeps its credit. |
| Overturn during attribution | Cancel the review. A stale submission cannot change balances or the restored node. |
| Single Hypothesis vote at `k=1` with auditor credit of +2 | Pending or settled, the +2 contributes zero. No slash. Preserve evidencer credit and prior cap and interaction usage. |
| Equal timestamps, balance 5 before a frozen −10 slash followed by +5 | Replay in commit order yields 5. Reversing the committed order in a separate fixture yields 0. |
| Frozen slash 10, balance 4 at the slash step, bounty fraction 0.5, sufficient cap | Deduct 4 and fund a bounty of 2. Removing an additional +2 credit does not increase the bounty. |
| Challenger A overturns X, X is restored, challenger B overturns X | A's bounty remains zero even after B succeeds. Only B's bounty can mature on the second overturn. |
| New campaign alongside a legacy database | Initialize a separate empty database and leave historical records untouched. |

---

## 14. v0.2.4 Hardening & Scheduling Plan

> **Status (`2026-12-27`):** **Implemented, with the artifact guard deferred per the decision log.** Consolidates the post-`v0.2.1` scheduling/hardening items carried forward from §11.6 together with all `v0.2.3` swarm-lab triage items from [AVGRS-Swarm-Lab-Log.md](docs/archive/AVGRS-Swarm-Lab-Log.md#campaign-findings-v023).
> - **Service boundary:** Keep `avgrs.core` (`core/lineage.py`, event formats, projection, and replay semantics) pure and unchanged. New scheduling, cooling-off, WIP, summary-pointer, and accounting guards live in `avgrs.protocol`, `avgrs.service`, `avgrs.server`, and `avgrs.client`.
> - **Explicitly deferred (out of `v0.2.4`):** Mechanical mutation clones (revisit alongside [§12 v0.2.2 canary generation](#12-v022-hardening-plan-draft)), cross-sponsor dispute deduplication (low urgency after `v0.2.3` Run `06`), and unscheduled E4/E5 items. Note for future plan: revisit the Shadow Quorum `pool_size < 4` Neutral fallback in a later milestone.

### 14.1 Shadow Quorums, Multi-Slot Scheduling & Multi-Evidencer Hiding

- **Shadow overlap:** Add configurable `shadow_overlap_rate` on `SEMANTIC_AUDIT` so a random fraction of reviews is secretly assigned to an additional independent reviewer.
- **Multi-slot plumbing:** Extend `work_assignments` (`PRIMARY KEY(item_id, work_kind, slot_idx)`, currently hardcoded to `slot_idx = 0`) to support concurrent overlapped slots (`required_acceptance_count + shadow_extra`). Hide `shadow_extra` from public read responses (`active_lease_count`, lease/activity feeds).
- **Pending hold:** Hold the stage transition in `PENDING` until the shadow check completes (reviewers already know random checks occur, so latency hiding is not required).
- **Disagreement resolution:** On shadow disagreement (`PASS` vs. `FAIL`), escalate to an **independent 3rd tiebreaker** (`slot_idx = 2`) to determine the verdict and slash the outlier. When `pool_size < 4` leaves no eligible 3rd sponsor, record **Neutral** (zero credit, zero slash) and finalize cleanly. *(Future-plan note: revisit `pool_size < 4` fallback behavior in a later milestone.)*
- **Direct upload + server-side hiding (no commit-reveal):** For multi-evidencer (`k >= 2`) `EVIDENCE_RUN` directions, evidencers upload payloads directly in a single async submission while the server hides partial `evidence_attestations` / `output_artifacts` / `metrics` from other evidencers (including under `OPEN_PICK` anonymized `VERIFIED` views) until all `k` submissions complete. Commit-reveal is dropped to avoid two-phase synchronization overhead and reveal-withholding griefing under AVGRS's trusted-server model.
- *(Deferred)* Mechanical mutation clones remain out of scope for `v0.2.4`.

### 14.2 Asymmetric per-`(Direction, work_kind)` Scheduling & `OPEN_PICK` Blinding Exception

- **Independent per-Direction policies:** Replace the hardcoded review-assigned vs. `EVIDENCE_RUN` EDF-queue split with configurable `scheduling_policies` supporting `BLIND_RANDOM | DEALT_HAND | OPEN_PICK` independently for **checker** work kinds (`SEMANTIC_AUDIT`, `ACCEPTANCE_REVIEW`, `DISPUTE_REVIEW`, `REPIN_REVIEW`, `ATTRIBUTION_REVIEW`) and **`EVIDENCE_RUN`** (e.g., a Direction may run `DEALT_HAND` for checkers while keeping `OPEN_PICK` for `EVIDENCE_RUN`).
- **`BLIND_RANDOM`:** Server-assigned exclusive weighted draw with blinded work context.
- **`OPEN_PICK`:** For wet-lab / specialized-hardware `EVIDENCE_RUN` (or opt-in checker Directions), expose anonymized `VERIFIED` nodes (stripping `created_by` and auditor actor IDs) strictly to authenticated `EVIDENCER` actors for that Direction while keeping `PROPOSAL` and `EVIDENCED` hidden.
- **`DEALT_HAND`:** Persist dealt hands server-side per `(sponsor_actor_id, work_kind, direction_id, window)` with configurable `dealt_hand_size` (e.g., `3–5`) and TTL so callers cannot re-deal in a loop to sample the queue.
- **Expertise filtering (`capability_tags`):** Add a new `capability_tags` field (on Direction/work requirements and actor/worker profiles) to match eligible specialists under `DEALT_HAND` and `OPEN_PICK`.
- **Wire additions:** Add optional `target_node_id` / `opaque_work_id` to `POST /api/v1/leases/claim` (permitted only under `OPEN_PICK` / `DEALT_HAND`, rejected under `BLIND_RANDOM`) plus a dedicated hand-fetch endpoint for `DEALT_HAND`.

### 14.3 Worker Check-in & Derived Timed Shortlist

- **Opt-in per Direction:** Gate worker check-in liveness filtering behind a per-Direction opt-in flag so deterministic `--test-clock` runs and low-frequency human reviewers do not starve.
- **Heartbeat endpoint:** Add `POST /api/v1/workers/checkin` (Bearer-authenticated heartbeat carrying `runner_types`, `capability_tags`, free slots, and short TTL `60–120s`, keyed by `effective_actor_id`) so `BLIND_RANDOM` draws from active distinct sponsors when opted in.
- **Derived timed shortlist:** Compute `[primary, backup_1, backup_2]` lazily with zero background cron by keying HMAC ordering off stage entry (`assigned_at` / `head_tx_id`) rather than `now`, widening eligibility as `now` passes `assigned_at + k * T`.

### 14.4 Per-Sponsor In-Flight WIP Cap & Fast-Fail Lottery-Farming Guard

- **Single per-Direction in-flight cap:** Replace the global `PROPOSAL`-only `max_active_proposals_per_sponsor = 20` with a single per-Direction **`max_in_flight_per_sponsor`** counting all nodes with `effective_stage in ACTIVE_STAGES` (`PROPOSAL`, `VERIFIED`, `EVIDENCED`) per `(direction_id, sponsor_actor_id)`. Exceeding the cap returns `429 RATE_LIMITED` on `createNode` while existing in-flight nodes continue progressing normally.
- **Fast-fail lottery-farming guard:** Pair with a per-sponsor rolling submission rate limit and/or brief post-`REJECTED` cooldown to block fast-fail spamming for favorable random reviewer draws.

### 14.5 Pre-Frontier Cooling-Off & `disputable_tx_ids` Affordance

- **Pre-frontier cooling-off (`acceptance_finality_delay_sec`):** Prospective per-Direction setting (default `0` for dev) delaying structural parent eligibility until `now >= accepted_at + acceptance_finality_delay_sec`, where `accepted_at = max(accepted_event.timestamp, last_redo_timestamp)` so rollback-redo cannot bypass cooling-off. Enforced in service/storage (`create_node_atomic`, `request_repin_atomic`, and `query_frontier`) while leaving pure `core/lineage.py` untouched. Reject premature parent pins by reusing **`409 PARENT_NOT_ACCEPTED`** with **`details.reason = "COOLING_OFF"`**.
- **`disputable_tx_ids` affordance:** Add `NodeDetailResponse.disputable_tx_ids: list[str]` reusing the exact `project((*log, probe), policy, now)` check from `open_dispute_atomic` so advertised disputable targets (including `PROPOSAL` rejections) never drift from accepted disputes.

### 14.6 Graph Discoverability, Re-Pin Artifact Checks, Visibility & Protocol/SDK Cleanup

- **Domain-blind `indexed_summary_pointers` (RFC 6901):**
  - Validate pointer syntax at `POST /api/v1/directions` (`400 SCHEMA_VALIDATION_FAILED` on invalid pointers).
  - Resolve and validate values at write time (`EVIDENCE_RUN` submission and, where applicable, node creation): **never truncate** — reject non-scalar values or strings exceeding the length cap (e.g., `128` chars) with `400 SCHEMA_VALIDATION_FAILED`.
  - Expose validated `summaries: dict[str, str]` across **`/graph` (`GraphNodeSummary`), `/nodes` (`NodeSummary`), and `/frontier` (`NodeSummary`)**.
- **Deferred server-side artifact guard.** The repinner decides whether changed artifacts are compatible. The service still enforces parent eligibility, cooling-off and existing review rules.
- **`REJECTED` visibility (locked as public):** Keep `REJECTED` nodes visible and unredacted on the public graph (rejecting reviewer `actor_id` stays public, matching `ACCEPTED`, with existing `rejected_unseal_delay_sec` unchanged). No separate owner-only hide toggle is added.
- **Disambiguate `ARTIFACT_MEDIA_TYPE_MISMATCH`:** Keep `400` for slot/reference validation (`gates.py`, `handlers.py`) and introduce a dedicated `409` error code for conflicting re-upload of an existing SHA-256 (`LocalFsBlobStore` / `register_blob_metadata`) prior to Rust M4 conformance lock.
- **`AvgrsClient` coverage completion:** Add remaining pure-stdlib wrappers for observability (`get_me`, `get_my_reputation`, `list_leases`, `list_activity`, `list_actors`), onboarding/admin/global-repin routes, `_test` hooks, `checkin_worker`, authenticated `GET /external-refs` directory mode, and `OPEN_PICK`/`DEALT_HAND` helpers.

### 14.7 `v0.2.3` Lab Triage Fixes & Version Release Bump

All open triage findings from the `v0.2.3` swarm lab campaign are promoted into `v0.2.4`:

- **MCP error observability parity:** Record `/mcp` tool-call errors (`400`, `404`, `429`) in `FrictionRingBuffer` so `GET /api/v1/activity?kinds=friction` reflects MCP client friction.
- **Disabled-user `rep_events` hardening:**
  - Prevent pre-disable `TX_ACTIVE` credits from resurrecting displayed rep after an account is disabled/zeroed (`00-discovery`).
  - Prevent slashes on disabled/zeroed accounts from minting `DISPUTE_BOUNTY` payouts when chronological folding evaluates before the disable/zeroing `INIT` (`06-challenges-overlap`).
- **MCP & discovery UX ergonomics:**
  - Resolve nested `body` argument friction on `claimLease` (`worker_id`) and `openDispute` (`target_tx_id`).
  - Align `claimLease` MCP tool docs with its `null` empty-queue return (vs. HTTP `204`).
  - Unify lease payload access (`payload` vs. `node.payload`) across `EVIDENCE_RUN` and blinded review work kinds.
  - Clarify blinded `opaque_work_id`, `tx_ids: []`, and rolled-back blinded parent visibility on tainted children (`02b`).
- **N1 & E2 follow-ups:**
  - Expand `receipt_consistency_error` to catch `"correct": false` (and related boolean contradiction synonyms).
  - Define Direction-level semantic-vs-empirical scope rubrics (§13.4 #6) so reviewers reliably distinguish audit-preventable errors from legitimate `EMPIRICAL_FAILURE`, and verify `ATTRIBUTION_REVIEW` in a live split-scope lab run.
- **Version-constant bump:** Bump `PROTOCOL_VERSION`, `SCHEMA_VERSION`, `pyproject.toml`, and `web/package.json` from `0.2.1` to `0.2.4` alongside regenerated `openapi.json`.

#### Decision Log

**2026-12-27 — Round 1 · v0.2.4 hardening and scheduling**

- **Core impact — None.** Both the working tree and the full round diff against `22c008e` were empty under `src/avgrs/core/`. Event formats and replay semantics remain unchanged.
- **Review independence.** The sole semantic shadow control is `shadow_overlap_rate` (0 disables overlap, 1 samples every ordinary audit). The draw stays stable for the stage head. Distinct sponsors may hold both audit slots or both required acceptance slots concurrently. A split audit waits for a third reviewer and penalizes the outlier. If the pool lacks a structural third sponsor, the primary verdict stands regardless of submission order and both votes settle at zero. Temporary unavailability leaves the review pending. Administrators can inspect pending evidence. Other workers see it only after quorum.
- **Routing.** Assigned checkers use weighted blind draws. Evidence defaults to open selection with untargeted claims preserved. Legacy EDF deployments retain their scheduler unless a policy or liveness requirement opts them in. Worker previews use claim eligibility and redaction. Hands persist per sponsor, Direction and kind (3 offers, 300 seconds). Check-in is opt-in with a 90-second default lifetime. The shortlist widens every 30 seconds. Capability tags filter eligible specialists.
- **Admission and lineage.** Default to 20 in-flight nodes and 20 submissions per rolling minute per sponsor and Direction. Retain the legacy scheduler setting as the default for newly created Directions that omit the cap. Snapshot the finality delay at acceptance and restart it on restoration. Creation, frontier and repin requests share the same boundary. The user explicitly deferred server-side artifact comparisons and metric tolerances. Compatibility remains the repinner's decision. Dispute discovery and submission use the same projection probe.
- **Read and wire contracts.** Omit missing summary paths, reject containers and strings over 128 characters, and publish scalar strings keyed by RFC 6901 pointer. Committed evidence overlays proposal summaries in submission order. Rejected nodes retain the existing unseal delay. Conflicting reuploads use 409 `ARTIFACT_METADATA_CONFLICT`. The SDK, MCP argument handling, friction recording, scope rubric and disabled-account accounting cover the §14.7 findings. Mechanical clones, dispute deduplication and E4/E5 remain deferred.
- **Verification.** The initial 23 expected failures became 43 passing tests with additional boundary coverage. The protocol, SDK, MCP lab and live conformance suite passed 800 tests with 29 skipped. A scripted loopback HTTP run on node `e92fde3ec89e479f922b92bfec53426a` split two FAIL votes across hypothesis and empirical scopes. A third sponsor confirmed hypothesis fault. Attribution appended no transaction, preserved rejection head `34d4cee20af74e2381f6894b7e63ae32`, and settled auditor/evidencer balances from 40/40 to 30/42. This controlled fixture exercised the live API with scripted actors.
- **Repository checks.** Ruff passed on all changed areas. Repository-wide Ruff reported 1,161 findings in untouched files. Bare pytest encountered conflicting archived worktree imports. With temporary CPU dependencies and a fresh conformance server, `pytest tests/` reported 1,087 passed, 29 skipped, 95 subtests passed and 10 failures. All ten also failed against the original source. They concern workspace defaults, Python 3.12 expectations, nested Git/worktrees, smoke imports, hook checks and unrelated lint.
- **Changes.** `dbbd1b7` added the failing contracts. `0ecac1a` updated service, server, protocol, regenerated OpenAPI, Python/web manifests and lockfiles. `30ddd56` added client coverage. `110ddf9` expanded `tests/v024/` and updated v0.2.1 and HTTP conformance expectations for concurrent acceptance, administrator-only partial evidence inspection, server-controlled release delays and mandatory FAIL scope. Generated OpenAPI matched the checked-in artifact, with protocol, schema and package versions aligned at 0.2.4.

### 14.8 Live swarm findings and calibration candidates (2026-12-27)

The [v0.2.4 campaign](docs/archive/AVGRS-Swarm-Lab-Log.md#v024-controlled-campaign) completed eleven ten-round trials. These are follow-up candidates, with no policy changes approved by the experiment.

- **Review quality.** Keep shadow overlap opt-in. On `9eb7df35` a shared error cost the correct dissenting verdict 7 reputation. Evaluate outlier settlement against later independent evidence. Test repeated-sum and equal-array FAIL receipts, including `face12c5`. Preserve honest negative results where scoring or evidence is wrong despite correct claim outputs (`b8408f6a`).
- **Liveness.** After two rollbacks `2704477a` exhausted a ten-sponsor strict pool. Expose the need for additional independent sponsors without weakening separation. Five-sponsor DOER_CHECKER recovery completed in Round 5 with a 120s finality delay.
- **Worker UX.** Return effective per-kind selection policies and document offered IDs. Hands produced 16 missing-ID refusals with the same number of accepted claims as open evidence. Keep defaults pending replication.
- **Calibration.** Repeat canary trials varying voluntary releases and WIP separately. Pressure resolved 2/10 compared with 6/10 in v023-05. Distinguish cached from settled balances and reconcile arbitrary agent case IDs before comparing throughput.

## 15. v0.2.5 private beta

See the [patch checklist](docs/protocol/v0.2.5-beta.md) and [operator runbook](deploy/beta/README.md).

#### Decision Log

**2026-12-27 — Round 1 · B0 through B5 on the local workstation**

- **Core impact — None.** The diff against `45f541a` is empty under `src/avgrs/core/`. Python, FastAPI, SQLite, local blobs and the compiled Observatory stay in place. Research events, replay rules, scheduling and verification gates are unchanged.
- **Deployment boundary.** One worker makes process-local admission limits enforceable. The base Compose project publishes two loopback listeners through Caddy and keeps the API internal. The owner accepts downtime when the machine is offline. Runtime quotas, a capped filesystem, a write reserve and rotating logs limit workstation impact. Provider credentials and audience checks belong to optional ingress. Replacing ingress requires no account recreation, migration or application changes.
- **Identity.** New ordinary participants receive one-time invitation links. A fragment is removed before explicit redemption. Login credentials expire after 30 days and browser sessions after at most eight hours. Scoped agent PATs end by the parent deadline. Recovery after expiry requires local bootstrap access and the stopped data lock. This avoids remotely redeemable recovery links without verified identity binding. The owner must verify the recipient and deliver the new credential privately. Session storage remains accessible to scripts on the same origin.
- **Compatibility and storage.** Non-beta HTTP callers retain the v0.2.4 invite and user response shapes unless they request extended governance metadata. The current clients opt in. Downloads are inert and HEAD preserves artifact metadata. Committed uploads can be replayed by hashing the stream at the reserve. Keyed subgraphs store fingerprints and recompute visible results. Restart recovery cleans only identifiable beta staging files. Legacy files without ownership evidence are preserved.
- **Changes.** `f743f4a` records portability. `302062d` adds the Makefile and deployment under `deploy/beta/`. `acd0783`, `c71a9e9`, `bfef3dc`, `5154386` and `f29e00a` cover protocol, server and service. `9eacd41` and `24a6081` cover the Observatory. `9344303` and `e73ee94` update the SDK. `6856147`, `49692f5`, `b11e246`, `da5a499`, `e649e3b` and `48a8e84` address review findings. `6727099` moves the exact release assertion from `tests/v024/test_round.py` into `tests/v025/test_beta_contract.py` and checks manifest versions and generated OpenAPI together. `58ab2e0` aligns Python and web packages, locks, schema and protocol at 0.2.5. Regenerated OpenAPI matches all 62 endpoint specifications.
- **Verification.** The initial seven failing deployment, governance and transport contracts and six later review regressions now pass. Both web builds passed. `make beta-rehearse` passed 93 checks including Firefox onboarding, agent proposal, audit and heartbeat, Docker log rotation, crash recovery, restart without the local TLS adapter, and restoration into fresh storage. The protocol, service, server, client, onboarding, observability, MCP and conformance suites passed 805 tests with 27 skipped. The full run with temporary CPU dependencies passed 1,193 tests with 28 skipped and 101 passing subtests. Its ten failures match the baseline by test name and concern workspace defaults, isolation, benchmark setup, hooks and lint. All 29 changed Python files passed Ruff lint and formatting. Repository-wide Ruff still reports 1,161 baseline findings.
- **Next decision.** The rehearsal used bounded temporary storage. The persistent Fedora loop mount needs interactive administrator access and remains for B6. The disposable stack is down. No tunnel was started or external access tested. B7 and B8 remain separate owner decisions. Rust, production identity and high availability remain deferred.
