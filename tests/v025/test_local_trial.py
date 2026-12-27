"""End-to-end SDK rehearsal using fresh storage and real loopback HTTP."""

import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from secrets import token_bytes, token_urlsafe

import pytest

from avgrs.client import (
    ApiClientError,
    ArtifactSlotSpec,
    AvgrsClient,
    DirectionSpec,
    ExecutionProfileSpec,
)
from avgrs.core.types import StageTTLs

SAMPLE = b"2 + 2 = 4\n"
DIRECTION = "beta-arithmetic"


@dataclass(frozen=True)
class Trial:
    node_id: str
    digest: str
    token_id: str
    participant: str = field(repr=False)
    agent: str = field(repr=False)
    auditor: str = field(repr=False)
    lease_id: str
    claim_token: str = field(repr=False)


def _submit(auditor, lease_id, claim_token):
    return auditor.submit_semantic_audit(
        lease_id,
        claim_token=claim_token,
        verdict="PASS",
        reason_code="OK",
        rubric_receipt={"matches": True},
        idempotency_key="trial-audit",
    )


def _join(owner, browser_url, username, role):
    invite = owner.create_invite(label=username, roles=[role], expires_in_sec=600)
    joined = AvgrsClient(browser_url).accept_invite(
        invite_code=invite["invite_code"], username=username
    )
    return AvgrsClient(browser_url, bearer_token=joined["token"])


def run_trial(browser_url, agent_url, admin_token):
    """Use only on an empty, disposable local deployment."""
    owner = AvgrsClient(browser_url, bearer_token=admin_token)
    alice = _join(owner, browser_url, "alice", "CONTRIBUTOR")
    bob = _join(owner, browser_url, "bob", "AUDITOR")
    common = ["READ_DIRECTION", "READ_OBSERVABILITY"]
    writer = alice.mint_token(
        "writer",
        scopes=[*common, "UPLOAD_ARTIFACT", "SUBMIT_PROPOSAL"],
        expires_in_sec=3600,
    )
    reader = bob.mint_token(
        "auditor", scopes=[*common, "CLAIM_LEASE"], expires_in_sec=3600
    )
    proposer = AvgrsClient(agent_url, bearer_token=writer["token"])
    auditor = AvgrsClient(agent_url, bearer_token=reader["token"])
    owner.create_direction(
        DirectionSpec(
            direction_id=DIRECTION,
            title="Arithmetic rehearsal",
            hypothesis_schema={"type": "object", "required": ["claim"]},
            verification_rubric="Check the sum against the input.",
            execution_profile=ExecutionProfileSpec(
                runner_type="arithmetic",
                evidence_schema={"type": "object"},
                input_slots=(ArtifactSlotSpec("sample", "text/plain", 1024),),
            ),
            stage_ttls=StageTTLs(600, 600, 600),
        )
    )
    owner.approve_direction(DIRECTION)
    sample = proposer.upload_artifact(SAMPLE, media_type="text/plain")
    node = proposer.create_node(
        DIRECTION,
        lineage_kind="NOVEL",
        payload={"claim": "2 + 2 = 4"},
        input_artifacts=[sample.to_artifact_ref("sample")],
    )
    lease = auditor.claim_lease(
        worker_id="bob-local",
        work_kind="SEMANTIC_AUDIT",
        direction_ids=[DIRECTION],
        requested_ttl_sec=60,
    )
    assert lease and lease.node_id == node["node_id"]
    renewal = auditor.renew_lease(
        lease.lease_id, claim_token=lease.claim_token, extend_sec=60
    )
    assert renewal.lease_id == lease.lease_id
    assert auditor.download_artifact(sample.sha256) == SAMPLE
    result = _submit(auditor, lease.lease_id, lease.claim_token)
    assert result.effective_stage == "VERIFIED"
    return Trial(
        node["node_id"],
        sample.sha256,
        writer["token_id"],
        alice.bearer_token,
        writer["token"],
        reader["token"],
        lease.lease_id,
        lease.claim_token,
    )


def verify_persistence(trial, browser_url, agent_url):
    participant = AvgrsClient(browser_url, bearer_token=trial.participant)
    agent = AvgrsClient(agent_url, bearer_token=trial.agent)
    auditor = AvgrsClient(agent_url, bearer_token=trial.auditor)
    assert participant.get_me()["actor_id"] == "alice"
    assert agent.get_me()["actor_id"] == "alice"
    assert auditor.get_node(trial.node_id)["node_id"] == trial.node_id
    assert agent.head_artifact(trial.digest).media_type == "text/plain"
    assert agent.download_artifact(trial.digest) == SAMPLE
    with pytest.raises(ApiClientError) as forbidden:
        participant.admin_list_users()
    assert forbidden.value.status_code == 403
    participant.revoke_token(trial.token_id)
    with pytest.raises(ApiClientError) as revoked:
        agent.get_me()
    assert revoked.value.status_code == 401
    assert participant.get_me()["actor_id"] == "alice"
    assert auditor.get_me()["actor_id"] == "bob"


def check_governance(owner, trial):
    """Verify administrative actions without disclosing a participant credential."""
    assert owner.admin_overview()["storage_bytes"] == len(SAMPLE)
    unused = owner.create_invite(
        label="pending", roles=["CONTRIBUTOR"], expires_in_sec=600
    )
    assert owner.admin_overview()["pending_invites"] == 1
    owner.admin_revoke_invite(unused["invite_id"])
    assert owner.admin_overview()["pending_invites"] == 0
    items = owner.admin_list_user_tokens("alice")["items"]
    assert {t["label"] for t in items} == {"Invited", "writer"}
    assert all("token" not in t for t in items)
    owner.admin_revoke_user_token("alice", trial.token_id)
    with pytest.raises(ApiClientError) as revoked:
        AvgrsClient(owner.base_url, bearer_token=trial.agent).get_me()
    assert revoked.value.status_code == 401
    session = AvgrsClient(owner.base_url, bearer_token=trial.participant)
    assert session.get_me()["actor_id"] == "alice"
    owner.admin_disable_user("alice")
    with pytest.raises(ApiClientError) as disabled:
        session.get_me()
    assert disabled.value.status_code == 401
    assert owner.admin_overview()["disabled_users"] == 1


@contextmanager
def serve_http(app, **options):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="warning", **options)
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            scheme = "https" if server.config.is_ssl else "http"
            yield f"{scheme}://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


@pytest.mark.parametrize("beta", [False, True], ids=["ordinary", "beta"])
def test_two_participants_across_restart(tmp_path, beta):
    pytest.importorskip("uvicorn")
    from avgrs.server.app import ServerConfig, create_app

    admin = token_urlsafe(32)
    config = ServerConfig(
        db_path=str(tmp_path / "trial.db"),
        blob_root=str(tmp_path / "blobs"),
        bootstrap_admin_token=admin,
        assignment_secret=token_bytes(32),
        use_sqlite_auth=True,
        **({"beta": True} if beta else {}),
    )
    with serve_http(create_app(config=config)) as url:
        trial = run_trial(url, url, admin)
    with serve_http(create_app(config=config)) as url:
        verify_persistence(trial, url, url)


def test_owner_credential_and_participant_governance(tmp_path):
    pytest.importorskip("uvicorn")
    from avgrs.server.app import ServerConfig, create_app

    config = ServerConfig(
        db_path=str(tmp_path / "trial.db"),
        blob_root=str(tmp_path / "blobs"),
        bootstrap_admin_token=token_urlsafe(32),
        assignment_secret=token_bytes(32),
        use_sqlite_auth=True,
        beta=True,
    )
    with serve_http(create_app(config=config)) as url:
        bootstrap = AvgrsClient(url, bearer_token=config.bootstrap_admin_token)
        owner = bootstrap.mint_token("owner-browser", expires_in_sec=28800)
        trial = run_trial(url, url, owner["token"])
        bootstrap.revoke_token(owner["token_id"])
    with serve_http(create_app(config=config)) as url:
        bootstrap = AvgrsClient(url, bearer_token=config.bootstrap_admin_token)
        new = bootstrap.mint_token("replacement", expires_in_sec=28800)
        check_governance(AvgrsClient(url, bearer_token=new["token"]), trial)


def test_full_beta_preserves_lease_replay_and_bounds_keyed_reads(tmp_path, monkeypatch):
    pytest.importorskip("uvicorn")
    import httpx

    from avgrs.server.app import ServerConfig, create_app

    admin = token_urlsafe(32)
    app = create_app(
        config=ServerConfig(
            beta=True,
            use_sqlite_auth=True,
            bootstrap_admin_token=admin,
            assignment_secret=token_bytes(32),
            db_path=str(tmp_path / "trial.db"),
            blob_root=str(tmp_path / "blobs"),
        )
    )
    store = app.state.service.auth_policy.store
    with serve_http(app) as url, httpx.Client(base_url=url, trust_env=False) as http:
        trial = run_trial(url, url, admin)
        auditor = AvgrsClient(url, bearer_token=trial.auditor)
        http.headers["Authorization"] = "Bearer " + admin
        path = "/api/v1/graph/subgraph"
        payload = {"seed_node_ids": [trial.node_id], "depth": 1}
        key = {"Idempotency-Key": "graph"}
        assert http.post(path, json=payload, headers=key).status_code == 200
        monkeypatch.setattr(store.beta_storage, "_remaining", lambda: 0)
        replay = _submit(auditor, trial.lease_id, trial.claim_token)
        assert replay.effective_stage == "VERIFIED"
        assert http.post(path, json=payload).status_code == 200
        assert http.post(path, json=payload, headers=key).status_code == 200
        other = {"Idempotency-Key": "new-key"}
        assert http.post(path, json=payload, headers=other).status_code == 507
        saved = store.idempotency.lookup(
            actor_id="owner", endpoint="extract_subgraph", key="graph"
        )
        assert saved is not None and saved.response_body is None
