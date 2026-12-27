"""Interactive preview must leave the operator's real stack alone."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

BETA = Path(__file__).resolve().parents[2] / "deploy/beta"


@pytest.fixture
def preview(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(BETA))
    import manage

    monkeypatch.setattr(manage, "BETA", tmp_path)
    monkeypatch.setenv("BETA_LOCAL_DIR", str(tmp_path / "persistent"))
    monkeypatch.setenv("BETA_PRIVATE_DIR", str(tmp_path / "persistent"))
    monkeypatch.setenv("BETA_DATA_DIR", str(tmp_path / "persistent"))
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "avgrs-beta")
    monkeypatch.setenv("COMPOSE_PROFILES", "external")
    return manage


def test_preview_lifecycle(preview, monkeypatch, capsys):
    commands = []
    private = preview.BETA / ".preview"
    persistent = preview.BETA / "persistent"
    persistent.mkdir()
    marker = persistent / "admin_token"
    marker.write_text("untouched")

    def docker(command, **options):
        commands.append(command)
        assert "compose.preview.yaml" in " ".join(command)
        assert "ingress" not in " ".join(command)
        env = options["env"]
        assert env["COMPOSE_PROJECT_NAME"].startswith("avgrs-preview-")
        assert "COMPOSE_PROFILES" not in env
        assert env["BETA_PRIVATE_DIR"] == str(private)
        assert "BETA_DATA_DIR" not in env
        active = (private / "owner_browser_pat").exists()
        return subprocess.CompletedProcess(command, 0, stdout=b"api" if active else b"")

    def mint(path):
        assert path == private and "--wait" in commands[-1]
        (path / "owner_browser_pat").write_text("secret-preview")

    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(preview, "mint_owner_pat", mint)
    old_mask = os.umask(0o077)
    try:
        preview.preview(stop=False)
        assert "--build" in commands[-1]
        bootstrap = (private / "admin_token").read_bytes()
        preview.preview(stop=False)
        assert (private / "admin_token").read_bytes() == bootstrap
        assert "--no-recreate" in commands[-1] and "--no-build" in commands[-1]
        assert "secret-preview" not in capsys.readouterr().out
        preview.preview(stop=True)
    finally:
        os.umask(old_mask)
    assert "down" in commands[-1] and "--volumes" in commands[-1]
    for name in (*preview.SECRET_FILES, "owner_browser_pat"):
        assert not (private / name).exists()
    assert marker.read_text() == "untouched"


@pytest.mark.parametrize("active", [True, False])
def test_failed_start_only_discards_fresh_preview(preview, monkeypatch, active):
    commands = []

    def docker(command, **options):
        commands.append(command)
        if "up" in command:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout=b"api" if active else b"")

    monkeypatch.setattr(subprocess, "run", docker)
    old_mask = os.umask(0o077)
    try:
        with pytest.raises(subprocess.CalledProcessError):
            preview.preview(stop=False)
    finally:
        os.umask(old_mask)
    assert ("down" in commands[-1]) is not active
    assert (preview.BETA / ".preview/admin_token").exists() is active


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker CLI unavailable")
def test_preview_overlay():
    raw = subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            "avgrs-preview-test",
            "-f",
            str(BETA / "compose.yaml"),
            "-f",
            str(BETA / "compose.preview.yaml"),
            "config",
            "--format",
            "json",
        ],
        env={
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("BETA_", "COMPOSE_"))
        },
    )
    config = json.loads(raw)
    assert set(config["services"]) == {"api", "proxy"}
    api = config["services"]["api"]
    mounts = {item["target"]: item for item in api["volumes"]}
    assert mounts["/data"]["type"] == "volume"
    options = config["volumes"][mounts["/data"]["source"]]["driver_opts"]
    assert options["type"] == "tmpfs" and "size=1536m" in options["o"]
    assert "ports" not in api
    assert all(
        port["host_ip"] == "127.0.0.1" for port in config["services"]["proxy"]["ports"]
    )
