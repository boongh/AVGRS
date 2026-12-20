"""LOCKED M1-T: Deterministic seeded property-based invariant tests (pure stdlib).

Exercises randomized adversarial traces mirroring the critical invariants
earmarked for future Rust v1.0 formal verification:
1. project(events, policy, now) purity & determinism
2. Strictly Linear Node History & Truncate-on-Forward-Progress sealing
3. Bounded Liveness (finite termination under adversarial voiding)
4. MAX_VOID_DEPTH and max_voids_per_node hard caps
5. Derived Transitive TAINTED soundness, cross-direction isolation & self-healing
6. ExternalRef canonicalization idempotence
7. RFC 6901 JSON Pointer round-trip escaping & resolution
"""

from __future__ import annotations

import random

import pytest

from avgrs.core import (
    ACTIVE_STAGES,
    TERMINAL_STAGES,
    CoreError,
    CoreErrorCode,
    GateType,
    InformationalEdge,
    InformationalRelation,
    LineageKind,
    NodeEvent,
    NodeStage,
    PinnedParent,
    apply_event,
    canonicalize_external_ref,
    compute_taint,
    is_informational_edge_active,
    parse_json_pointer,
    project,
    resolve_json_pointer,
    validate_informational_edge,
    validate_structural_parents,
)

from ._helpers import (
    make_accepted_log,
    make_advance,
    make_created,
    make_policy,
    make_reject,
    make_void,
)

_NEXT_FORWARD: dict[NodeStage, tuple[NodeStage, GateType]] = {
    NodeStage.PROPOSAL: (NodeStage.VERIFIED, GateType.SEMANTIC),
    NodeStage.VERIFIED: (NodeStage.EVIDENCED, GateType.EVIDENCE),
    NodeStage.EVIDENCED: (NodeStage.ACCEPTED, GateType.ACCEPTANCE),
}


def _random_valid_trace(rng: random.Random) -> tuple[list[NodeEvent], object, float]:
    policy = make_policy(
        proposal_sec=rng.uniform(20.0, 80.0),
        verified_sec=rng.uniform(20.0, 80.0),
        evidenced_sec=rng.uniform(20.0, 80.0),
        appeal_cooldown_sec=rng.choice([0.0, 5.0, 15.0]),
        max_void_depth=rng.randint(1, 4),
        max_voids_per_node=rng.randint(0, 6),
    )
    t = 10.0
    log: list[NodeEvent] = [make_created(seq=1, tx_id="tx_1", timestamp=t)]
    sealed_void_ids: set[str] = set()
    seq = 2

    for _ in range(rng.randint(5, 25)):
        cur = project(log, policy, now=t)
        if cur.effective_stage is NodeStage.EXPIRED:
            break

        action = rng.choice(["advance", "reject", "undo", "redo", "wait"])
        if action == "wait":
            t += rng.uniform(0.0, 12.0)
            continue

        candidate: NodeEvent | None = None
        if action == "advance" and cur.base_stage in _NEXT_FORWARD:
            nxt, gate = _NEXT_FORWARD[cur.base_stage]
            t_try = max(t, (cur.cooldown_until or t)) + rng.uniform(0.0, 3.0)
            if cur.stage_deadline is not None and t_try >= cur.stage_deadline:
                continue
            candidate = make_advance(seq, f"tx_{seq}", t_try, cur.base_stage, nxt, gate)
            if cur.last_void_tx_id is not None:
                sealed_void_ids.add(cur.last_void_tx_id)
        elif action == "reject" and cur.base_stage in {
            NodeStage.PROPOSAL,
            NodeStage.EVIDENCED,
        }:
            gate = (
                GateType.SEMANTIC
                if cur.base_stage is NodeStage.PROPOSAL
                else GateType.ACCEPTANCE
            )
            t_try = max(t, (cur.cooldown_until or t)) + rng.uniform(0.0, 3.0)
            if cur.stage_deadline is not None and t_try >= cur.stage_deadline:
                continue
            candidate = make_reject(seq, f"tx_{seq}", t_try, cur.base_stage, gate)
            if cur.last_void_tx_id is not None:
                sealed_void_ids.add(cur.last_void_tx_id)
        elif action == "undo" and len(cur.active_chain) > 1:
            target = rng.choice(cur.active_chain[1:]).tx_id
            t_try = t + rng.uniform(0.0, 3.0)
            candidate = make_void(seq, f"tx_{seq}", t_try, target_tx_id=target)
        elif action == "redo" and cur.last_void_tx_id is not None:
            t_try = t + rng.uniform(0.0, 3.0)
            candidate = make_void(
                seq, f"tx_{seq}", t_try, target_tx_id=cur.last_void_tx_id
            )

        if candidate is None:
            continue

        try:
            nxt_proj = apply_event(log, candidate, policy)
        except CoreError as exc:
            assert exc.code in {
                CoreErrorCode.STAGE_EXPIRED,
                CoreErrorCode.APPEAL_COOLDOWN_ACTIVE,
                CoreErrorCode.VOID_LIMIT_REACHED,
                CoreErrorCode.INVALID_TRANSITION,
            }
            continue

        log.append(candidate)
        t = candidate.timestamp
        seq += 1

        # Invariant checks after every accepted event:
        assert nxt_proj.total_voids <= policy.max_voids_per_node
        assert nxt_proj.void_depth <= policy.max_void_depth
        assert nxt_proj.active_chain[0].tx_id == "tx_1"
        assert len(nxt_proj.active_tx_ids) == len(nxt_proj.active_chain)

        # Sealed voids can NEVER be redone once forward progress cleared redo_stack
        if sealed_void_ids and nxt_proj.effective_stage is not NodeStage.EXPIRED:
            sealed_target = next(iter(sealed_void_ids))
            bad_redo = make_void(seq, f"tx_bad_{seq}", t, target_tx_id=sealed_target)
            with pytest.raises(CoreError) as exc_info:
                apply_event(log, bad_redo, policy)
            assert exc_info.value.code in {
                CoreErrorCode.INVALID_TRANSITION,
                CoreErrorCode.VOID_LIMIT_REACHED,
            }

    return log, policy, t


class TestProjectionProperties:
    @pytest.mark.parametrize("seed", range(40))
    def test_determinism_linear_history_void_bounds_and_bounded_liveness(self, seed):
        rng = random.Random(10_000 + seed)
        log, policy, t_end = _random_valid_trace(rng)
        snapshot = list(log)

        # 1. Purity & Determinism
        p_a = project(log, policy, now=t_end)
        p_b = project(log, policy, now=t_end)
        assert p_a == p_b
        assert log == snapshot

        # 2. Active chain has strictly unique stages in strict monotonic order
        stage_rank = {
            NodeStage.PROPOSAL: 0,
            NodeStage.VERIFIED: 1,
            NodeStage.EVIDENCED: 2,
            NodeStage.ACCEPTED: 3,
            NodeStage.REJECTED: 3,
        }
        ranks = []
        for ev in p_a.active_chain:
            if ev.kind.value == "NODE_CREATED":
                ranks.append(stage_rank[NodeStage.PROPOSAL])
            elif ev.kind.value == "STAGE_ADVANCED":
                ranks.append(stage_rank[ev.to_stage])  # type: ignore[union-attr]
            elif ev.kind.value == "NODE_REJECTED":
                ranks.append(stage_rank[NodeStage.REJECTED])
        assert ranks == sorted(ranks)
        assert len(ranks) == len(set(ranks))

        # 3. Bounded Liveness: advancing `now` past active stage_deadline terminates
        if p_a.base_stage in ACTIVE_STAGES:
            assert p_a.stage_deadline is not None
            p_future = project(log, policy, now=p_a.stage_deadline + 1.0)
            assert p_future.effective_stage is NodeStage.EXPIRED
        else:
            assert p_a.effective_stage in TERMINAL_STAGES
            assert p_a.stage_deadline is None


class TestLineageAndTaintProperties:
    @pytest.mark.parametrize("seed", range(25))
    def test_random_dag_transitive_taint_self_heal_and_cross_dir_isolation(self, seed):
        rng = random.Random(20_000 + seed)
        pol_a = make_policy("dir_a", appeal_cooldown_sec=10.0)
        pol_b = make_policy("dir_b", appeal_cooldown_sec=10.0)

        logs_a: dict[str, list[NodeEvent]] = {}
        projs: dict[str, object] = {}
        children_of: dict[str, set[str]] = {}
        t = 10.0

        # Build a valid random DAG of 8 ACCEPTED nodes in dir_a
        for i in range(8):
            nid = f"a{i}"
            existing = list(logs_a.keys())
            if not existing or rng.random() < 0.25:
                kind = LineageKind.NOVEL
                parents: list[PinnedParent] = []
            elif len(existing) == 1 or rng.random() < 0.6:
                kind = LineageKind.EXPLOIT
                pid = rng.choice(existing)
                parents = [PinnedParent(pid, f"{pid}_4")]
            else:
                kind = LineageKind.COMBINED
                p1, p2 = rng.sample(existing, 2)
                parents = [PinnedParent(p1, f"{p1}_4"), PinnedParent(p2, f"{p2}_4")]

            validate_structural_parents(nid, "dir_a", kind, parents, projs, pol_a)
            log = make_accepted_log(
                nid,
                direction_id="dir_a",
                prefix=nid,
                t0=t,
                lineage_kind=kind,
                parents=parents,
            )
            logs_a[nid] = log
            projs[nid] = project(log, pol_a, now=t + 30.0)
            for p in parents:
                children_of.setdefault(p.parent_node_id, set()).add(nid)
            t += 40.0

        # Port a random dir_a node into dir_b via PORTED_FROM + emit SUPPORTS
        ported_src = rng.choice(list(logs_a.keys()))
        b_log = make_accepted_log("b0", direction_id="dir_b", prefix="b0", t0=t)
        projs["b0"] = project(b_log, pol_b, now=t + 30.0)
        port_edge = InformationalEdge(
            "b0", ported_src, InformationalRelation.PORTED_FROM, source_tx_id="b0_1"
        )
        sup_edge = InformationalEdge(
            ported_src,
            "b0",
            InformationalRelation.SUPPORTS,
            source_tx_id=f"{ported_src}_4",
        )
        validate_informational_edge(port_edge, projs)
        validate_informational_edge(sup_edge, projs)

        # Undo a random dir_a node's evidence -> compute expected BFS descendants
        victim = rng.choice(list(logs_a.keys()))
        expected_tainted: set[str] = set()
        queue = list(children_of.get(victim, set()))
        while queue:
            cur = queue.pop()
            if cur not in expected_tainted:
                expected_tainted.add(cur)
                queue.extend(children_of.get(cur, set()))

        undo_ev = make_void(5, f"{victim}_5", t + 50.0, target_tx_id=f"{victim}_3")
        projs[victim] = apply_event(logs_a[victim], undo_ev, pol_a)

        for nid in logs_a:
            assert compute_taint(nid, projs).tainted is (nid in expected_tainted)

        # Cross-direction PORTED_FROM node b0 MUST remain untainted!
        assert compute_taint("b0", projs).tainted is False
        # If victim was ported_src, its SUPPORTS edge must automatically deactivate!
        assert is_informational_edge_active(sup_edge, projs) is (victim != ported_src)

        # Redo victim's undo -> EVERY descendant self-heals & SUPPORTS reactivates!
        redo_ev = make_void(6, f"{victim}_6", t + 55.0, target_tx_id=f"{victim}_5")
        projs[victim] = apply_event([*logs_a[victim], undo_ev], redo_ev, pol_a)
        for nid in logs_a:
            assert compute_taint(nid, projs).tainted is False
        assert is_informational_edge_active(sup_edge, projs) is True


class TestMetricsAndExternalRefProperties:
    @pytest.mark.parametrize("seed", range(30))
    def test_json_pointer_escape_roundtrip(self, seed):
        rng = random.Random(30_000 + seed)
        alphabet = ["a", "b", "/", "~", "0", "1", "~0", "~1", ""]
        tokens = [
            "".join(rng.choices(alphabet, k=rng.randint(1, 5)))
            for _ in range(rng.randint(1, 4))
        ]
        pointer = "".join(
            "/" + tok.replace("~", "~0").replace("/", "~1") for tok in tokens
        )

        assert parse_json_pointer(pointer) == tuple(tokens)

        doc: object = 123.45
        for tok in reversed(tokens):
            doc = {tok: doc}
        assert resolve_json_pointer(doc, pointer) == (True, 123.45)

    @pytest.mark.parametrize("seed", range(30))
    def test_external_ref_canonicalization_idempotence(self, seed):
        rng = random.Random(40_000 + seed)
        yy = rng.randint(15, 26)
        mm = rng.randint(1, 12)
        num = rng.randint(1000, 99999)
        ver = rng.choice(["", "v1", "v2"])
        samples = [
            f"https://arxiv.org/abs/{yy:02d}{mm:02d}.{num:04d}{ver}",
            f"http://arxiv.org/pdf/{yy:02d}{mm:02d}.{num:04d}{ver}.pdf",
            f"arXiv:{yy:02d}{mm:02d}.{num:04d}{ver}",
            f"https://doi.org/10.{rng.randint(1000, 9999)}/Paper.{seed}.ABC",
            f"DOI: 10.{rng.randint(1000, 9999)}/paper.{seed}.abc",
            f"HTTPS://Example.COM:443/path/{seed}/?utm_source=x&k={seed}#frag",
        ]
        for raw in samples:
            c1 = canonicalize_external_ref(raw)
            c2 = canonicalize_external_ref(c1)
            assert c1 == c2
