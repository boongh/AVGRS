"""Local operator commands for the AVGRS beta."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
from datetime import UTC, datetime
from http.client import HTTPConnection
from pathlib import Path
from uuid import UUID

import snapshot
from entrypoint import read_secret
from storage import DATABASE, check_capacity, free_bytes, lock_directory, require_space

BETA = Path(__file__).resolve().parent
SECRET_FILES = ("admin_token", "assignment_secret")


def private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"Directory must be operator-owned and private: {path}")


def initialize(private: Path) -> None:
    private_directory(private)
    for name in SECRET_FILES:
        path = private / name
        try:
            with path.open("x", encoding="ascii") as secret:
                secret.write(secrets.token_urlsafe(48) + "\n")
        except FileExistsError:
            pass
        read_secret(path)
    print(f"Bootstrap files are ready in {private}")


def mint_owner_pat(private: Path) -> None:
    token = read_secret(private / "admin_token")
    connection = HTTPConnection("127.0.0.1", 8100, timeout=10)
    try:
        connection.request(
            "POST",
            "/api/v1/me/tokens",
            json.dumps({"label": "owner-browser", "expires_in_sec": 28800}),
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status != 201:
            raise ValueError(f"Owner PAT request failed with HTTP {response.status}")
        result = json.loads(response.read(4096))
    finally:
        connection.close()
    if not isinstance(result, dict) or not isinstance(result.get("token"), str):
        raise ValueError("Unexpected owner PAT response")
    path = private / "owner_browser_pat"
    staging = private / ".owner_browser_pat.tmp"
    staging.unlink(missing_ok=True)
    with staging.open("x", encoding="ascii") as out:
        out.write(result["token"] + "\n")
    staging.replace(path)
    print(f"Eight-hour owner browser PAT saved to {path}")


def recover_participant(private: Path, data: Path, actor_id: str) -> Path:
    """Run offline using the matching server environment and the API's data lock."""
    from avgrs.service import ServiceError, SqliteTokenAuthPolicy, SystemClock

    private_directory(private)
    secret = read_secret(private / "admin_token")
    with os.fdopen(lock_directory(data), "rb"):
        snapshot.regular_file(data / DATABASE)
        require_space(data, 1 << 20)
        policy = SqliteTokenAuthPolicy(
            db_path=str(data / DATABASE), clock=SystemClock(), beta=True
        )
        try:
            owner = policy.authenticate("Bearer " + secret)
            fd, filename = tempfile.mkstemp(
                dir=private, prefix="participant-", suffix=".pat"
            )
            path = Path(filename)
            try:
                with os.fdopen(fd, "w") as out, policy.store.transaction():
                    raw = policy.recover_participant(actor=owner, actor_id=actor_id)
                    out.write(raw + "\n")
                    out.flush()
                    os.fsync(out.fileno())
                    require_space(data)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return path
        except ServiceError as exc:
            raise ValueError("Recovery refused for this identity") from exc
        finally:
            policy.store._db.close()


def compose(
    *args: str, overlay: bool = False, capture: bool = False
) -> subprocess.CompletedProcess[str]:
    files = ["-f", str(BETA / "compose.yaml")]
    if overlay:
        files.extend(
            ["-f", str(BETA / "compose.ingress.yaml"), "--profile", "external"]
        )
    return subprocess.run(
        ["docker", "compose", "--env-file", "/dev/null", *files, *args],
        check=True,
        stdout=subprocess.PIPE if capture else None,
        text=True,
    )


def preview(*, stop: bool) -> None:
    """Run an independent loopback project with a disposable Docker volume."""
    private = BETA / ".preview"
    if private.is_symlink():
        raise ValueError("Preview directory must not be a symlink")
    private_directory(private)
    project = hashlib.sha256(f"{os.getuid()}:{BETA}".encode()).hexdigest()[:12]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BETA_", "AVGRS_", "CF_", "TUNNEL_", "COMPOSE_"))
    }
    env.update(
        BETA_UID=str(os.getuid()),
        BETA_GID=str(os.getgid()),
        BETA_PRIVATE_DIR=str(private),
        COMPOSE_PROJECT_NAME=f"avgrs-preview-{project}",
    )
    command = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-f",
        str(BETA / "compose.yaml"),
        "-f",
        str(BETA / "compose.preview.yaml"),
    ]

    def discard() -> None:
        subprocess.run([*command, "down", "--volumes"], env=env, check=True)
        for name in (*SECRET_FILES, "owner_browser_pat", ".owner_browser_pat.tmp"):
            (private / name).unlink(missing_ok=True)

    with os.fdopen(lock_directory(private, ".operator.lock"), "rb"):
        if stop:
            discard()
            return
        active = subprocess.run(
            [*command, "ps", "--quiet", "--status", "running"],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
        ).stdout
        initialize(private)
        try:
            subprocess.run(
                [
                    *command,
                    "up",
                    "-d",
                    "--no-recreate",
                    "--wait",
                    "--wait-timeout",
                    "60",
                    "--no-build" if active else "--build",
                ],
                env=env,
                check=True,
            )
            mint_owner_pat(private)
        except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt):
            if not active:
                discard()
            raise
        print("Open http://127.0.0.1:8100 and sign in with the saved PAT.")
        print("Agent API at http://127.0.0.1:8101")
        print("Stopping the API erases preview data. Use make beta-preview-down.")


def prepare_ingress(private: Path) -> tuple[str, str]:
    credentials = private / "tunnel_credentials.json"
    info = snapshot.regular_file(credentials)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Tunnel credentials must be operator-owned and private")
    settings_path = private / "ingress.json"
    snapshot.regular_file(settings_path)
    settings: object = json.loads(settings_path.read_text())
    if not isinstance(settings, dict):
        raise ValueError("Ingress settings must be a JSON object")
    names = ("browser_host", "agent_host", "browser_audience", "agent_audience")
    browser, agent, browser_aud, agent_aud = (
        str(settings.get(name, "")) for name in names
    )
    dns_label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    hostname = rf"(?:{dns_label}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?"
    if browser == agent or not all(re.fullmatch(hostname, h) for h in (browser, agent)):
        raise ValueError("Ingress requires two distinct DNS hostnames")
    audiences = (browser_aud, agent_aud)
    if browser_aud == agent_aud or not all(
        re.fullmatch(r"[a-f0-9]{64}", a) for a in audiences
    ):
        raise ValueError(
            "Ingress requires a distinct Access audience for each hostname"
        )
    team = str(settings.get("team_name", ""))
    if not re.fullmatch(dns_label, team):
        raise ValueError("Ingress requires an Access team name")
    try:
        tunnel = str(UUID(str(settings.get("tunnel_id", ""))))
    except ValueError:
        raise ValueError("Ingress requires a valid named tunnel UUID") from None
    rules = [
        {
            "hostname": host,
            "service": f"http://ingress:{port}",
            "originRequest": {
                "httpHostHeader": host,
                "access": {"required": True, "teamName": team, "audTag": [audience]},
            },
        }
        for host, port, audience in zip(
            (browser, agent), (8200, 8201), audiences, strict=True
        )
    ]
    config = {
        "tunnel": tunnel,
        "credentials-file": "/run/secrets/tunnel_credentials",
        "ingress": [*rules, {"service": "http_status:404"}],
    }
    path = private / "tunnel_config.json"
    staging = private / ".tunnel_config.tmp"
    staging.unlink(missing_ok=True)
    with staging.open("x", encoding="ascii") as out:
        json.dump(config, out)
    staging.replace(path)
    return browser, agent


def stop_ingress() -> None:
    # Compose only needs valid interpolation for container removal.
    os.environ.update(
        BETA_BROWSER_HOST="browser.invalid", BETA_AGENT_HOST="agent.invalid"
    )
    compose("rm", "--stop", "--force", "cloudflared", "ingress", overlay=True)


def api_running() -> bool:
    result = compose("ps", "--status", "running", "--quiet", "api", capture=True)
    return bool(result.stdout.strip())


def run(args: argparse.Namespace) -> None:
    if os.getuid() == 0 or os.getgid() == 0:
        raise ValueError("Run beta operator commands as the workstation user")
    if args.command in {"preview", "preview-down"}:
        preview(stop=args.command == "preview-down")
        return
    local = Path(os.environ.get("BETA_LOCAL_DIR", BETA / ".local")).resolve()
    data = Path(os.environ.get("BETA_DATA_DIR", local / "data")).resolve()
    private = Path(os.environ.get("BETA_PRIVATE_DIR", local / "private")).resolve()
    if (
        data == private
        or data in private.parents
        or data == local
        or data in local.parents
    ):
        raise ValueError("Keep operator files and secrets outside the API data mount")
    os.environ.update(
        BETA_DATA_DIR=str(data),
        BETA_PRIVATE_DIR=str(private),
        BETA_UID=str(os.getuid()),
        BETA_GID=str(os.getgid()),
    )
    private_directory(local)
    with os.fdopen(lock_directory(local, ".operator.lock"), "rb"):
        dispatch(args, local, private, data)


def dispatch(args: argparse.Namespace, local: Path, private: Path, data: Path) -> None:
    command = args.command
    if command == "init":
        initialize(private)
    elif command == "owner-pat":
        private_directory(private)
        mint_owner_pat(private)
    elif command == "recover-participant":
        check_capacity(data, mount_required=True)
        path = recover_participant(private, data, args.actor_id)
        print(f"Replacement participant login saved to {path}")
    elif command == "build":
        compose("build")
    elif command == "up":
        check_capacity(data, mount_required=True)
        if not (data / DATABASE).exists():
            require_space(data)
        for name in SECRET_FILES:
            read_secret(private / name)
        compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "60")
    elif command == "status":
        compose("ps", "--all")
        if data.is_mount():
            print(f"Beta data available {free_bytes(data) // 1024**2} MiB")
        else:
            print(f"Beta data filesystem is unmounted at {data}")
    elif command == "logs":
        compose("logs", "--tail", "100", "api", "proxy")
    elif command == "down":
        compose("down", "--remove-orphans")
    elif command == "connect":
        check_capacity(data, mount_required=True)
        if not api_running():
            raise ValueError("Start the local beta before connecting ingress")
        browser, agent = prepare_ingress(private)
        os.environ.update(BETA_BROWSER_HOST=browser, BETA_AGENT_HOST=agent)
        compose(
            "up",
            "-d",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "60",
            "cloudflared",
            overlay=True,
        )
    elif command == "disconnect":
        stop_ingress()
    elif command == "backup":
        check_capacity(data, mount_required=True)
        path = args.path or local / "backups" / datetime.now(UTC).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        target = path.parent.resolve() / path.name
        if target == data or data in target.parents:
            raise ValueError("Backups must be outside the API data mount")
        private_directory(target.parent)
        running = api_running()
        try:
            if running:
                compose("stop", "api")
            with os.fdopen(lock_directory(data), "rb"):
                snapshot.backup(data, target)
        finally:
            if running:
                compose("start", "--wait", "--wait-timeout", "60", "api")
        print(f"Backup verified and saved to {target}")
    elif command == "restore":
        check_capacity(data, mount_required=True)
        with os.fdopen(lock_directory(data), "rb"):
            snapshot.restore(args.path.resolve(strict=True), data)
        print(f"Backup verified and restored to {data}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in (
        "init",
        "owner-pat",
        "preview",
        "preview-down",
        "build",
        "up",
        "status",
        "logs",
        "down",
        "connect",
        "disconnect",
    ):
        commands.add_parser(command)
    commands.add_parser("recover-participant").add_argument("actor_id")
    commands.add_parser("backup").add_argument("path", type=Path, nargs="?")
    commands.add_parser("restore").add_argument("path", type=Path)
    os.umask(0o077)
    try:
        run(parser.parse_args())
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            f"Docker Compose exited with status {exc.returncode}"
        ) from None
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
