"""Local beta admission, recovery and quota contracts."""

import asyncio
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch

import pytest

from avgrs.server.app import ServerConfig, create_app
from avgrs.service import ServiceError, SqliteStateStore

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

API = "/api/v1"
BLOBS = API + "/artifacts"
STREAM = API + "/events/stream"


@pytest.fixture
def config(tmp_path: Path) -> ServerConfig:
    return ServerConfig(
        beta=True,
        use_sqlite_auth=True,
        db_path=str(tmp_path / "state.sqlite3"),
        blob_root=str(tmp_path / "blobs"),
        bootstrap_admin_token=token_urlsafe(32),
        assignment_secret=b"x" * 32,
    )


def headers(cfg: ServerConfig) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.bootstrap_admin_token}"}


def limited(cfg: ServerConfig, **limits: int) -> ServerConfig:
    return replace(cfg, beta_limits=replace(cfg.beta_limits, **limits))


@pytest.mark.parametrize(
    "flag",
    [
        "enable_mcp",
        "enable_test_clock",
        "auto_approve_directions",
        "enable_free_registration",
        "allow_unauthenticated_dev",
        "conformance_tokens",
    ],
)
def test_unsafe_flags(config: ServerConfig, flag: str) -> None:
    with pytest.raises(ValueError):
        create_app(config=replace(config, **{flag: True}))
    assert not Path(config.db_path).exists()


def test_strict_startup(config: ServerConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AVGRS_ADMIN_TOKEN", raising=False)
    for bad in (
        replace(config, use_sqlite_auth=False),
        replace(config, bootstrap_admin_token=None),
        replace(config, bootstrap_admin_token="x" * 31),
        replace(config, bootstrap_admin_token="é" * 32),
        replace(config, assignment_secret=b"x" * 31),
        replace(config, assignment_secret=None),
    ):
        with pytest.raises(ValueError):
            create_app(config=bad)
    with pytest.raises(ValueError):
        create_app(config=config, enable_test_clock=True)
    with pytest.raises(ValueError):
        create_app(config=config, actor_tokens={})
    assert not Path(config.db_path).exists()


def test_cli(config: ServerConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    from avgrs.server.__main__ import main

    monkeypatch.setenv("AVGRS_ADMIN_TOKEN", token_urlsafe(32))
    monkeypatch.setenv("AVGRS_ASSIGNMENT_SECRET", token_urlsafe(32))
    args = [
        "--beta",
        "--sqlite-auth",
        "--db-path",
        config.db_path,
        "--blob-root",
        config.blob_root,
    ]
    with patch("uvicorn.run") as serve:
        main(args)
        assert serve.call_args.kwargs["access_log"] is False
        assert serve.call_args.kwargs["workers"] == 1
        assert serve.call_args.kwargs["proxy_headers"] is False
        monkeypatch.setenv("AVGRS_ASSIGNMENT_SECRET", "é" * 32)
        with pytest.raises(SystemExit):
            main(args)
        serve.assert_called_once()


def test_routes_and_body(config: ServerConfig) -> None:
    with TestClient(create_app(config=limited(config, json_bytes=5))) as c:
        for path in ("/docs", "/redoc", "/openapi.json", "/mcp"):
            assert c.get(path).status_code == 404
        assert c.get(API + "/health").status_code == 200
        assert c.get(BLOBS + "/" + "a" * 64).status_code == 401
        assert c.get(API + "/directions").status_code == 401
        for data in (b"123456", iter([b"123", b"456"])):
            assert c.post(API + "/invites/accept", content=data).status_code == 413
        assert c.post(API + "/invites/accept", content=b"12345").status_code == 400


def test_accounting(config: ServerConfig) -> None:
    cfg = limited(config, actor_bytes=4, artifact_bytes=5)
    for _ in range(2):
        app = create_app(config=cfg)
        store = app.state.service.auth_policy.store
        with TestClient(app, headers=headers(cfg)) as c:
            for key in ({"Idempotency-Key": "once"}, {}, {"Idempotency-Key": "once"}):
                result = c.post(
                    BLOBS, headers={**key, "Content-Type": "text/html"}, content=b"1234"
                )
                assert result.status_code == 201
            assert store.beta_storage_usage("owner") == store.beta_storage_usage() == 4
            assert store.beta_storage_usage("other") == 0
            assert c.post(BLOBS, content=b"5").status_code == 507
            assert c.post(BLOBS, content=b"123456").status_code == 413
            download = c.get(BLOBS + "/" + result.json()["sha256"])
            assert download.content == b"1234"
            assert download.headers["content-disposition"] == "attachment"
            assert download.headers["content-type"] == "application/octet-stream"
            assert download.headers["x-content-type-options"] == "nosniff"
            assert store.beta_storage_usage() == 4
            assert len(list(Path(cfg.blob_root).rglob("*.json"))) == 1


def test_cleanup(config: ServerConfig) -> None:
    cfg = limited(config, actor_bytes=5, artifact_bytes=5, temp_bytes=8)
    with TestClient(create_app(config=cfg), headers=headers(cfg)) as c:
        assert (
            c.post(
                BLOBS, content=b"12345", headers={"Idempotency-Key": "double"}
            ).status_code
            == 507
        )
        assert (
            c.post(
                BLOBS, content=b"1234", headers={"X-Expected-Sha256": "0" * 64}
            ).status_code
            == 400
        )
        assert c.post(BLOBS, content=iter([b"12345", b"6"])).status_code == 413
        assert not list(Path(cfg.blob_root).rglob("*"))
        assert c.post(BLOBS, content=b"12345").status_code == 201


@pytest.mark.parametrize("limits", [{"data_bytes": 1}, {"reserve_bytes": 2**62}])
def test_full_keeps_reads(config: ServerConfig, limits: dict[str, int]) -> None:
    with TestClient(
        create_app(config=limited(config, **limits)), headers=headers(config)
    ) as c:
        assert c.post(BLOBS, content=b"x").status_code == 507
        assert c.post(API + "/admin/invites", json={}).status_code == 507
        assert c.get(API + "/me").status_code == 200
        assert c.get(API + "/directions").status_code == 200


def test_database_growth_rollback(config: ServerConfig) -> None:
    app = create_app(config=limited(config, data_bytes=4 << 20))
    store = app.state.service.auth_policy.store
    with pytest.raises(ServiceError) as caught, store.transaction():
        store._db.execute("INSERT INTO shadow_seed VALUES(2,zeroblob(5000000))")
    assert caught.value.status_code == 507
    with store.transaction(write=False):
        assert (
            store._db.execute("SELECT id FROM shadow_seed WHERE id=2").fetchone()
            is None
        )
    with TestClient(app, headers=headers(config)) as c:
        assert c.get(API + "/me").status_code == 200
        assert c.post(BLOBS, content=b"ok").status_code == 201


def test_actor_rate(config: ServerConfig) -> None:
    cfg = limited(config, actor_burst=1, actor_refill=0)
    with TestClient(create_app(config=cfg), headers=headers(cfg)) as c:
        assert c.get(API + "/directions").status_code == 200
        assert c.get(API + "/directions").status_code == 429


@pytest.mark.parametrize("budget", ["streams", "requests", "actor_requests"])
def test_slots(config: ServerConfig, budget: str) -> None:
    cfg = limited(config, **{budget: 1})
    with TestClient(create_app(config=cfg), headers=headers(cfg)) as c:
        with c.stream("GET", STREAM) as first:
            lines = first.iter_lines()
            assert next(lines) == ": keepalive"
            with c.stream("GET", STREAM) as second:
                assert second.status_code == 429
        with c.stream("GET", STREAM) as third:
            assert third.status_code == 200


@pytest.mark.parametrize(
    ("limits", "status"),
    [
        ({"uploads": 1}, 429),
        ({"actor_uploads": 1}, 429),
        ({"temp_bytes": 4}, 507),
        ({"actor_bytes": 4}, 507),
    ],
)
def test_concurrent_uploads(
    config: ServerConfig, limits: dict[str, int], status: int
) -> None:
    app = create_app(config=limited(config, **limits))
    policy = app.state.service.auth_policy
    owner = policy.authenticate(headers(config)["Authorization"])
    _, token = policy.mint_token(
        actor=owner,
        label="upload",
        scopes=frozenset({"UPLOAD_ARTIFACT"}),
        expires_at=time.time() + 900,
    )

    async def run() -> None:
        waiting, finish = asyncio.Event(), asyncio.Event()

        async def upload(bearer: str, first: bool) -> int:
            result = 0
            sent = False

            async def receive() -> Mapping[str, object]:
                nonlocal sent
                if first and sent:
                    waiting.set()
                    await finish.wait()
                    return {"type": "http.request", "body": b""}
                sent = True
                return {
                    "type": "http.request",
                    "body": b"abc" if first else b"de",
                    "more_body": first,
                }

            async def send(message: Mapping[str, object]) -> None:
                nonlocal result
                if message["type"] == "http.response.start":
                    value = message["status"]
                    assert isinstance(value, int)
                    result = value

            await app(
                {
                    "type": "http",
                    "method": "POST",
                    "path": BLOBS,
                    "headers": [(b"authorization", bearer.encode())],
                    "query_string": b"",
                },
                receive,
                send,
            )
            return result

        async with asyncio.timeout(4):
            first = asyncio.create_task(upload(headers(config)["Authorization"], True))
            await waiting.wait()
            try:
                assert await upload("Bearer " + token, False) == status
            finally:
                finish.set()
            assert await first == 201
            assert policy.store.beta_storage_usage("owner") == 3

    asyncio.run(run())


def join(c: TestClient, config: ServerConfig) -> dict[str, str]:
    code = c.post(
        API + "/admin/invites",
        headers=headers(config),
        json={"label": "trial", "roles": ["CONTRIBUTOR"], "expires_in_sec": 900},
    ).json()["invite_code"]
    token = c.post(
        API + "/invites/accept", json={"invite_code": code, "username": "Taylor"}
    ).json()["token"]
    return {"Authorization": "Bearer " + token}


def test_cross_actor_accounting(config: ServerConfig) -> None:
    app = create_app(config=limited(config, actor_bytes=3))
    with TestClient(app) as c:
        participant = join(c, config)
        for auth in (headers(config), participant):
            assert c.post(BLOBS, content=b"abc", headers=auth).status_code == 201
            assert c.post(BLOBS, content=b"x", headers=auth).status_code == 507
        with patch.object(Path, "rglob", side_effect=AssertionError("rescan")):
            assert c.get(API + "/directions", headers=participant).status_code == 200
            assert c.post(BLOBS, content=b"abc", headers=participant).status_code == 201
    reopened = SqliteStateStore(config.db_path)
    assert reopened.beta_storage_usage() == 3
    assert reopened.beta_storage_usage("owner") == 3
    assert reopened.beta_storage_usage("taylor") == 3


def test_publication_rollback(config: ServerConfig) -> None:
    from avgrs.service.beta_storage import full

    app = create_app(config=config)
    store = app.state.service.auth_policy.store
    with TestClient(app, headers=headers(config)) as c:
        with patch.object(
            store, "register_blob_metadata", side_effect=lambda _: full()
        ):
            assert c.post(BLOBS, content=b"abc").status_code == 507
        assert not [p for p in Path(config.blob_root).rglob("*") if p.is_file()]
        assert store.beta_storage_usage() == store.beta_storage_usage("owner") == 0
        assert c.post(BLOBS, content=b"abc").status_code == 201


def test_streamed_json_stops_reading() -> None:
    from starlette.requests import Request
    from starlette.types import Message

    from avgrs.server.limits import bounded_body

    async def run() -> None:
        parts = iter([b"123", b"45"])

        async def receive() -> Message:
            return {"type": "http.request", "body": next(parts), "more_body": True}

        request = Request({"type": "http", "headers": []}, receive)
        with pytest.raises(ServiceError) as caught:
            await bounded_body(request, 4)
        assert caught.value.status_code == 413

    asyncio.run(run())


@pytest.mark.parametrize("change", ["revoke", "disable", "expire"])
def test_live_stream(config: ServerConfig, change: str) -> None:
    app = create_app(config=limited(config, actor_streams=1))
    policy = app.state.service.auth_policy
    owner = policy.authenticate(headers(config)["Authorization"])
    with TestClient(app) as c:
        auth = join(c, config)
        actor = policy.authenticate(auth["Authorization"])
        _, other = policy.mint_token(
            actor=actor,
            label="second",
            scopes=frozenset({"READ_OBSERVABILITY"}),
            expires_at=time.time() + 900,
        )
        with c.stream("GET", STREAM, headers=auth) as response:
            lines = response.iter_lines()
            assert next(lines) == ": keepalive"
            assert app.state.service.event_sink.subscriber_count == 1
            with c.stream(
                "GET", STREAM, headers={"Authorization": "Bearer " + other}
            ) as r:
                assert r.status_code == 429
            if change == "disable":
                policy.disable_user(actor=owner, target_actor_id="taylor")
            elif change == "revoke":
                policy.revoke_token(actor=actor, token_id=actor.token_id)
            else:
                with policy.store.transaction():
                    policy.store._db.execute(
                        "UPDATE api_tokens SET expires_at=0 WHERE token_id=?",
                        (actor.token_id,),
                    )
            deadline = time.monotonic() + 2
            while app.state.service.event_sink.subscriber_count:
                assert time.monotonic() < deadline
                time.sleep(0.02)
        if change != "disable":
            assert (
                c.get(
                    API + "/me", headers={"Authorization": "Bearer " + other}
                ).status_code
                == 200
            )


@pytest.mark.parametrize("operation", ["upload", "invite"])
def test_keyed_retries_at_reserve(config, monkeypatch, operation):
    app = create_app(config=config)
    storage = app.state.service.auth_policy.store.beta_storage
    with TestClient(app, headers=headers(config)) as client:
        if operation == "upload":
            url = BLOBS
            body = {"content": b"sample"}
        else:
            url = API + "/admin/invites"
            body = {
                "json": {
                    "label": "trial",
                    "roles": ["CONTRIBUTOR"],
                    "expires_in_sec": 900,
                }
            }
        key = {"Idempotency-Key": "first"}
        first = client.post(url, **body, headers=key)
        assert first.status_code == 201
        monkeypatch.setattr(storage, "_remaining", lambda: -1)
        retry = client.post(url, **body, headers=key)
        if operation == "upload":
            assert retry.status_code == 201 and retry.json() == first.json()
            assert (
                client.post(url, content=b"different", headers=key).status_code == 409
            )
        else:
            assert (
                retry.status_code == 409
                and first.json()["invite_code"] not in retry.text
            )
        assert (
            client.post(url, **body, headers={"Idempotency-Key": "next"}).status_code
            == 507
        )
