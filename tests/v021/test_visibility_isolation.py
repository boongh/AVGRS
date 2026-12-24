"""Visibility must agree across direct reads, projections, aggregates and SSE."""

import asyncio
import json

import pytest

from ._swarm import AUDIT, RUN


@pytest.mark.parametrize("stage", ["PROPOSAL", "VERIFIED", "EVIDENCED"])
@pytest.mark.parametrize("suffix", ["", "/events", "/lineage", "/repins"])
def test_inflight_direct_reads_are_private(swarm, stage, suffix):
    s = swarm()
    s.direction(blind_review_leases=True)
    nid = s.propose()
    if stage != "PROPOSAL":
        s.audit()
    if stage == "EVIDENCED":
        s.evidence()
    path = f"/nodes/{nid}{suffix}"
    for who in ("author-pat", "local", "admin"):
        view = s.get(path, who)
        if suffix == "/repins":
            assert view["items"] == []
        else:
            assert nid in json.dumps(view)
    public = (
        ("reader", "auditor") if suffix == "/repins" else (None, "reader", "auditor")
    )
    for who in public:
        assert s.get(path, who, status=404)["error"]["code"] == "NOT_FOUND"


def test_owner_gets_evidence_without_actor_or_attestation_identifiers(swarm):
    s = swarm()
    s.direction(blind_review_leases=True)
    nid = s.evidenced()
    path = f"/nodes/{nid}"
    owner = s.get(path, "author-pat")
    assert owner["evidence_attestations"][0]["evidence_payload"]["primary_score"] == 1
    for view in (owner, s.get(path + "/events", "author")):
        raw = json.dumps(view)
        for field in ('"actor_id"', '"attestation_id"', '"auditor"', '"runner"'):
            assert field not in raw


def test_unblind_reads_stay_public(swarm):
    s = swarm()
    s.direction()
    nid = s.evidenced()
    assert s.get(f"/nodes/{nid}")["effective_stage"] == "EVIDENCED"


def test_publication_and_rollback_reapply_visibility(swarm):
    s = swarm()
    s.direction(blind_review_leases=True)
    nid = s.accepted()
    path = f"/nodes/{nid}"
    assert s.get(path)["effective_stage"] == "ACCEPTED"
    undo = s.overturn(nid)
    s.get(path, status=404)
    assert nid not in json.dumps(s.get("/directions/lab/graph"))
    s.overturn(nid, undo, actor="other", judge="appeal")
    assert s.get(path)["effective_stage"] == "ACCEPTED"


def test_expiry_uses_effective_stage(swarm):
    s = swarm()
    s.direction(blind_review_leases=True)
    nid = s.propose()
    s.clock.advance(600)
    assert s.get(f"/nodes/{nid}")["effective_stage"] == "EXPIRED"


def test_rejected_delay_covers_detail_collections_and_counts(swarm):
    s = swarm()
    s.direction(blind_review_leases=True, rejected_unseal_delay_sec=5)
    nid = s.propose(external_refs=["https://example.org/paper"])
    s.audit(verdict="FAIL")
    s.clock.advance(4)
    s.get(f"/nodes/{nid}", status=404)
    for path in ("/directions/lab/nodes", "/directions/lab/graph", "/activity"):
        assert nid not in json.dumps(s.get(path, "reader"))
    assert not s.get("/external-refs", "reader")["items"]
    s.clock.advance(1)
    assert s.get(f"/nodes/{nid}")["effective_stage"] == "REJECTED"
    assert s.get("/external-refs", "reader")["items"][0]["node_count"] == 1


@pytest.mark.parametrize(
    "path",
    [
        "/directions/lab/nodes",
        "/directions/lab/graph",
        "/edges",
        "/activity",
        "/leases",
        "/disputes",
        "/external-refs?uri=https://example.org/paper",
        "/graph/subgraph",
        "/lineage",
    ],
)
def test_projections_exclude_hidden_nodes_even_from_visible_neighbors(swarm, path):
    s = swarm()
    s.direction(blind_review_leases=True)
    ref = "https://example.org/paper"
    visible = s.accepted(external_refs=[ref])
    if path == "/edges":
        target = s.accepted(
            informational_edges=[{"relation": "REVISES", "target_node_id": visible}]
        )
    if path == "/disputes":
        dispute = s.dispute(visible)
    hidden = s.propose(
        actor="other",
        external_refs=[ref],
        parent=s.node(visible),
        informational_edges=[{"relation": "REVISES", "target_node_id": visible}],
    )
    s.audit()
    s.dispute(hidden, actor="other")
    evidence_lease = s.claim("replica", RUN)

    def read(who):
        if path == "/graph/subgraph":
            return s.request(
                "POST", path, who, {"seed_node_ids": [visible], "depth": 2}
            )
        if path == "/lineage":
            return s.get(f"/nodes/{visible}/lineage", who)
        return s.get(path, who)

    marker = evidence_lease["lease_id"] if path == "/leases" else hidden
    assert marker in json.dumps(read("admin"))
    view = json.dumps(read("reader"))
    assert marker not in view and hidden not in view
    assert visible in view
    if path == "/edges":
        assert [e["source_node_id"] for e in read("reader")["items"]] == [target]
    if path == "/disputes":
        assert [d["dispute_id"] for d in read("reader")["items"]] == [
            dispute["dispute_id"]
        ]


def test_hidden_work_does_not_inflate_aggregates(swarm):
    s = swarm()
    s.direction(blind_review_leases=True)
    ref = "https://example.org/paper"
    s.accepted(external_refs=[ref])
    actors = s.get("/actors", "reader")
    s.propose(actor="other", external_refs=[ref])
    s.claim("third", AUDIT)
    assert s.get("/actors", "reader") == actors
    assert s.get("/external-refs", "reader")["items"][0]["node_count"] == 1
    assert s.get("/external-refs", "admin")["items"][0]["node_count"] == 2


async def stream_until_marker(app, actor, ready):
    """Drive the streaming ASGI endpoint without buffering an infinite response."""
    disconnected = asyncio.Event()
    chunks = []

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
        elif body := message.get("body"):
            chunks.append(body.decode())
            ready.set()
            if "visible-marker" in chunks[-1]:
                disconnected.set()

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "method": "GET",
            "path": "/api/v1/events/stream",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {actor}".encode())],
        },
        receive,
        send,
    )
    return "".join(chunks)


@pytest.mark.parametrize("delay", [None, 30])
def test_sse_filters_each_subscriber_without_revealing_submission_ids(swarm, delay):
    s = swarm()
    options = {} if delay is None else {"rejected_unseal_delay_sec": delay}
    s.direction(blind_review_leases=True, **options)
    s.direction("visible-marker")

    async def check():
        admin, owner, reader = asyncio.Event(), asyncio.Event(), asyncio.Event()
        streams = [
            asyncio.create_task(stream_until_marker(s.app, who, event))
            for who, event in (
                ("admin", admin),
                ("author-pat", owner),
                ("reader", reader),
            )
        ]
        await asyncio.gather(admin.wait(), owner.wait(), reader.wait())
        nid = await asyncio.to_thread(s.propose)
        await asyncio.to_thread(s.audit, verdict="PASS" if delay is None else "FAIL")
        tx = s.node(nid)["head_tx_id"]
        await asyncio.to_thread(s.propose, direction="visible-marker")
        privileged, owned, public = await asyncio.gather(*streams)
        assert nid in owned
        assert "visible-marker" in public and nid in privileged
        assert nid not in public and tx not in public

    async def run():
        await asyncio.wait_for(check(), timeout=5)

    asyncio.run(run())


@pytest.mark.parametrize(
    "path", ["/activity", "/leases", "/directions/lab/graph", "/nodes/{nid}/lineage"]
)
def test_owner_projections_do_not_identify_workers(swarm, path):
    s = swarm()
    s.direction(blind_review_leases=True)
    nid = s.evidenced()
    path = path.format(nid=nid)
    admin = s.get(path, "admin")
    assert nid in json.dumps(admin)
    raw = json.dumps(s.get(path, "author-pat"))
    for worker in ("runner", "auditor"):
        assert f'"{worker}"' not in raw
    for lease in s.get("/leases", "admin")["items"]:
        assert "att_" + lease["lease_id"] not in raw


@pytest.mark.parametrize("scenario", ["accepted", "unsealed", "rollback"])
def test_sse_tracks_visibility_of_public_dispute_events(swarm, scenario):
    s = swarm()
    opts = {"rejected_unseal_delay_sec": 5} if scenario == "unsealed" else {}
    s.direction(blind_review_leases=True, **opts)
    s.direction("visible-marker")
    if scenario == "unsealed":
        nid = s.propose()
        s.audit(verdict="FAIL")
        s.clock.advance(5)
    else:
        nid = s.accepted()
    if scenario == "rollback":
        s.overturn(nid)

    async def check():
        ready = asyncio.Event()
        stream = asyncio.create_task(stream_until_marker(s.app, "reader", ready))
        await ready.wait()
        await asyncio.to_thread(s.dispute, nid, "other")
        await asyncio.to_thread(s.propose, direction="visible-marker")
        public = await stream
        assert "visible-marker" in public
        assert (nid in public) == (scenario != "rollback")

    asyncio.run(asyncio.wait_for(check(), timeout=5))
