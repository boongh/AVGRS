"""Opt-in, disposable Docker rehearsal. No deployed instance or real DNS needed."""

import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex

import httpx
import pytest
from test_local_trial import SAMPLE, run_trial, serve_http, verify_persistence

from avgrs.client import AvgrsClient

ROOT = Path(__file__).resolve().parents[2]
BETA = ROOT / "deploy/beta"
WEB = "http://127.0.0.1:8100"
AGENT = "http://127.0.0.1:8101"


def check_log_rotation(compose):
    """Exercise Docker's local driver with tiny segments and synthetic data."""
    image = compose("images", "-q", "api", capture=True).strip()
    container = subprocess.check_output(
        [
            "docker",
            "create",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--memory=64m",
            "--pids-limit=16",
            "--log-driver=local",
            "--log-opt=max-size=16k",
            "--log-opt=max-file=2",
            "--entrypoint=python",
            image,
            "-c",
            "print('oldest-marker')\nfor _ in range(256): print('x'*1024)\n"
            "print('newest-marker')",
        ],
        text=True,
    ).strip()
    try:
        subprocess.run(["docker", "start", container], check=True)
        assert subprocess.check_output(["docker", "wait", container]).strip() == b"0"
        log = subprocess.check_output(["docker", "logs", container])
        assert b"newest-marker" in log and b"oldest-marker" not in log
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True)


def check_observatory(directory, env):
    from test_browser import SIGN_IN, SIGN_IN_SUBMIT, Browser

    subprocess.run(
        [sys.executable, str(BETA / "manage.py"), "owner-pat"], env=env, check=True
    )
    credential = directory / "private/owner_browser_pat"
    assert credential.stat().st_mode & 0o777 == 0o600
    with Browser(directory, "compose") as browser:
        browser.command("WebDriver:SetWindowRect", {"width": 1440, "height": 900})
        browser.command("WebDriver:SetTimeouts", {"implicit": 5000})
        browser.navigate(WEB)
        browser.assert_signed_out()
        browser.type_into(
            f"{SIGN_IN} input[type=password]", credential.read_text().strip()
        )
        browser.click(SIGN_IN_SUBMIT)
        browser.wait_for_role("owner", "SYSTEM_ADMIN")
        browser.click("nav button:has(.lucide-gauge)")
        browser.wait_for(
            "overview metrics through proxy",
            "return document.querySelector('.beta-overview-metrics')"
            "?.textContent.includes('Storage used');",
        )
        browser.click("nav button:has(.lucide-key-round)")
        browser.wait_for(
            "local agent URL",
            "return document.body.innerText.includes(arguments[0]);",
            "AVGRS_BASE_URL=" + AGENT,
        )


def check_optional_ingress(directory, monkeypatch, pat):
    """A local TLS ingress for one read, removed before the base stack restarts."""
    from fastapi import FastAPI, Header, HTTPException, Response

    cert = directory / "test.crt"
    key = directory / "test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
    )
    app = FastAPI()
    secret = token_hex(24)

    @app.get("/api/v1/me")
    def identify(authorization: str = Header(), x_trial_key: str = Header()):
        if x_trial_key != secret:
            raise HTTPException(403)
        upstream = httpx.get(
            AGENT + "/api/v1/me",
            headers={"Authorization": authorization},
            trust_env=False,
        )
        return Response(upstream.content, status_code=upstream.status_code)

    with (
        monkeypatch.context() as patch,
        serve_http(app, ssl_certfile=str(cert), ssl_keyfile=str(key)) as url,
    ):
        patch.setenv("SSL_CERT_FILE", str(cert))
        client = AvgrsClient(
            url, bearer_token=pat, extra_headers={"X-Trial-Key": secret}
        )
        assert client.get_me()["actor_id"] == "alice"


@contextmanager
def isolated_stack(tmp_path):
    """Never adopt a running stack, operator secrets or an existing data root."""
    from storage import check_capacity, require_space

    project = "avgrs-trial-" + token_hex(6)
    private = tmp_path / "private"
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    check_capacity(data)
    require_space(data, 64 << 20)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BETA_", "AVGRS_", "CF_", "TUNNEL_", "COMPOSE_"))
    }
    env.update(
        BETA_LOCAL_DIR=str(tmp_path),
        BETA_PRIVATE_DIR=str(private),
        BETA_DATA_DIR=str(data),
        BETA_UID=str(os.getuid()),
        BETA_GID=str(os.getgid()),
        COMPOSE_PROJECT_NAME=project,
    )
    subprocess.run(
        [sys.executable, str(BETA / "manage.py"), "init"], env=env, check=True
    )
    # Only label this test's empty directory. The operator's persistent mount
    # supplies its own filesystem context and never gets relabelled here.
    overlay = tmp_path / "test.yaml"
    overlay.write_text(
        'services:\n  api:\n    volumes:\n      - "${BETA_DATA_DIR}:/data:Z"\n'
    )

    def compose(*args, capture=False):
        return subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                "/dev/null",
                "-p",
                project,
                "-f",
                str(BETA / "compose.yaml"),
                "-f",
                str(overlay),
                *args,
            ],
            check=True,
            env=env,
            text=True,
            stdout=subprocess.PIPE if capture else None,
        ).stdout

    def start():
        try:
            compose("up", "--wait", "--wait-timeout", "60", "--no-build", "-d")
        except subprocess.CalledProcessError:
            compose("logs", "--tail", "12", "proxy")
            raise
        assert set(compose("ps", "--services", capture=True).split()) == {
            "api",
            "proxy",
        }
        ids = compose("ps", "-q", capture=True).split()
        containers = json.loads(subprocess.check_output(["docker", "inspect", *ids]))
        for item in containers:
            config = item["HostConfig"]
            assert config["ReadonlyRootfs"] and not config["Privileged"]
            assert config["CapDrop"] == ["ALL"]
            assert config["Memory"] > 0 and config["NanoCpus"] > 0
            assert config["PidsLimit"] > 0
            assert config["LogConfig"]["Type"] == "local"
            assert config["LogConfig"]["Config"]["max-size"]
            assert config["LogConfig"]["Config"]["max-file"] == "4"
            assert not item["Config"]["User"].startswith("0:")
            for bindings in config["PortBindings"].values():
                assert all(b["HostIp"] == "127.0.0.1" for b in bindings)
            for mount in item["Mounts"]:
                if mount["Type"] == "bind":
                    assert Path(mount["Source"]).is_relative_to(tmp_path)
        return {item["Image"] for item in containers}

    compose("build")
    try:
        images = start()
        yield compose, start, images, env
    finally:
        compose("down", "--rmi", "local")


@pytest.mark.skipif(
    os.getenv("AVGRS_RUN_BETA_COMPOSE") != "1",
    reason="explicit opt-in required to build and run isolated containers",
)
def test_disposable_deployment(monkeypatch):
    monkeypatch.syspath_prepend(str(BETA))
    # Pytest retains tmp_path for later inspection. Discard credentials instead.
    with tempfile.TemporaryDirectory(prefix="avgrs-trial-") as temp:
        rehearse(Path(temp), monkeypatch)


def rehearse(tmp_path, monkeypatch):
    import snapshot
    from storage import check_capacity

    with isolated_stack(tmp_path) as (compose, start, images, env):
        admin = (tmp_path / "private/admin_token").read_text().strip()
        with httpx.Client(trust_env=False) as http:
            assert http.get(WEB).status_code == 200
            assert http.get(WEB + "/beta-config.json").json()["agentBaseUrl"] == AGENT
            assert http.get(AGENT).status_code == 404
            for route in ("/admin/users", "/me/tokens", "/admin/invites"):
                assert http.get(AGENT + "/api/v1" + route).status_code == 404
            for base in (WEB, AGENT):
                assert http.get(base + "/api/v1/directions").status_code == 401
                assert (
                    http.get(base, headers={"Host": "other.invalid"}).status_code == 421
                )
        check_log_rotation(compose)
        trial = run_trial(WEB, AGENT, admin)
        check_observatory(tmp_path, env)
        with httpx.Client(trust_env=False) as http:
            result = http.get(
                f"{AGENT}/api/v1/artifacts/{trial.digest}",
                headers={"Authorization": f"Bearer {trial.agent}"},
            )
            assert result.content == SAMPLE
            assert result.headers["content-type"] == "application/octet-stream"
            assert result.headers["content-disposition"] == "attachment"
            assert "no-store" in result.headers["cache-control"]
            assert result.headers["x-content-type-options"] == "nosniff"
        check_optional_ingress(tmp_path, monkeypatch, trial.agent)
        logs = compose("logs", capture=True)
        for secret in (admin, trial.agent, trial.participant, trial.auditor):
            if secret in logs:
                pytest.fail("Credential found in service logs")
        compose("down")
        saved = tmp_path / "snapshot"
        snapshot.backup(tmp_path / "data", saved)
        assert start() == images
        verify_persistence(trial, WEB, AGENT)
        compose("down")
        restored = tmp_path / "restored"
        restored.mkdir(mode=0o700)
        check_capacity(restored)
        snapshot.restore(saved, restored)
        env["BETA_DATA_DIR"] = str(restored)
        assert start() == images
        verify_persistence(trial, WEB, AGENT)
