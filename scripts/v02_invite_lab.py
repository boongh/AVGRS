"""Serve the AVGRS v0.2 SQLite-auth server, MCP endpoint, and built UI on one origin.

Automates Steps 1 and 2 of manual invite-link testing with no external reverse proxy
or Vite config changes:
  - `/api/*`, `/mcp*`, `/openapi.json`, `/docs`, `/redoc` -> AVGRS FastAPI app
  - `/assets/*` and real files in `web/dist/` -> static file response
  - `/`, `/join`, and other SPA GET/HEAD paths -> `web/dist/index.html`

Usage:
  .venv/bin/python scripts/v02_invite_lab.py
  .venv/bin/python scripts/v02_invite_lab.py --name invite-test --port 8000 --build
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from ntpath import isreserved
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import uvicorn
from starlette.responses import FileResponse

from avgrs.server import ServerConfig, create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"
DIST_DIR = WEB_DIR / "dist"
EXPERIMENTS_DIR = REPO_ROOT / "experiments"

BACKEND_EXACT_PATHS = frozenset({"/api", "/mcp", "/openapi.json", "/docs", "/redoc"})
BACKEND_PREFIXES = ("/api/", "/mcp/")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

ASGIApp = Callable[
    [
        dict[str, Any],
        Callable[[], Awaitable[dict[str, Any]]],
        Callable[[dict[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]


def _is_backend_path(path: str) -> bool:
    return path in BACKEND_EXACT_PATHS or path.startswith(BACKEND_PREFIXES)


def wrap_spa(api_app: ASGIApp, dist_root: Path) -> ASGIApp:
    """Wrap FastAPI with same-origin static/SPA serving while preserving lifespan."""
    resolved_root = dist_root.resolve()
    index_file = resolved_root / "index.html"

    async def asgi(
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope["type"] == "http" and scope["method"] in {"GET", "HEAD"}:
            path = str(scope.get("path", "/"))
            if not _is_backend_path(path):
                rel = path.lstrip("/")
                candidate = (resolved_root / rel).resolve() if rel else None
                if (
                    candidate is not None
                    and candidate.is_relative_to(resolved_root)
                    and candidate.is_file()
                ):
                    await FileResponse(candidate)(scope, receive, send)
                    return
                last_segment = rel.rsplit("/", 1)[-1]
                if path in {"/", "/join"} or "." not in last_segment:
                    await FileResponse(index_file)(scope, receive, send)
                    return
        await api_app(scope, receive, send)

    return asgi


def validate_lab_name(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name) or isreserved(name):
        raise argparse.ArgumentTypeError("Use a lowercase name, e.g. invite-test")
    target = (EXPERIMENTS_DIR / name).resolve()
    if target.parent != EXPERIMENTS_DIR.resolve():
        raise argparse.ArgumentTypeError("Name must stay inside experiments/")
    return name


def build_web_ui() -> None:
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm not found on PATH; run `npm --prefix web run build`")
    print("Building Observatory UI (web/dist/)...", flush=True)
    subprocess.run([npm, "--prefix", str(WEB_DIR), "run", "build"], check=True)


def build_app(
    *,
    db_path: Path,
    blob_root: Path,
    admin_token: str,
    assignment_secret: bytes,
    dist_root: Path = DIST_DIR,
    enable_free_registration: bool = False,
    enable_test_clock: bool = False,
    auto_approve: bool = False,
) -> ASGIApp:
    if not (dist_root / "index.html").is_file():
        raise RuntimeError(
            f"Missing built UI at {dist_root / 'index.html'}. "
            "Run with --build or `npm --prefix web run build`."
        )
    api_app = create_app(
        config=ServerConfig(
            db_path=str(db_path),
            blob_root=str(blob_root),
            enable_test_clock=enable_test_clock,
            enable_mcp=True,
            auto_approve_directions=auto_approve,
            use_sqlite_auth=True,
            bootstrap_admin_token=admin_token,
            enable_free_registration=enable_free_registration,
            assignment_secret=assignment_secret,
        )
    )
    return wrap_spa(api_app, dist_root)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--name",
        type=validate_lab_name,
        default=None,
        help="Persist state under experiments/<name>/ (omit for disposable temp DB)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--build",
        action="store_true",
        help="Run `npm --prefix web run build` before starting",
    )
    parser.add_argument(
        "--free-registration",
        action="store_true",
        help="Enable POST /api/v1/auth/register (loopback only)",
    )
    parser.add_argument(
        "--test-clock",
        action="store_true",
        help="Enable /api/v1/_test/clock endpoints (loopback only)",
    )
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="Create new Directions directly in ACTIVE instead of PENDING_APPROVAL",
    )
    return parser


def _print_banner(
    *,
    origin: str,
    storage_label: str,
    admin_token: str,
    generated_admin: bool,
    reopening: bool,
) -> None:
    token_note = " (generated)" if generated_admin else " (from AVGRS_ADMIN_TOKEN)"
    print("\n=== AVGRS v0.2 Invite Lab ===", flush=True)
    print(f"Origin / Observatory : {origin}", flush=True)
    print(f"Join route           : {origin}/join?invite=<INVITE_CODE>", flush=True)
    print(f"MCP endpoint         : {origin}/mcp", flush=True)
    print(f"Storage              : {storage_label}", flush=True)
    if not reopening:
        print(f"Owner bearer token   : {admin_token}{token_note}", flush=True)
    else:
        print(f"Owner bearer token   : <AVGRS_ADMIN_TOKEN>{token_note}", flush=True)
    print("\nNext steps:")
    print(f"  1. Open {origin} and connect with Server base URL {origin}")
    print("     and the owner bearer token above.")
    print("  2. Open Tokens -> Invite a researcher -> Generate invitation.")
    print("  3. Open the copied /join?invite=... link in an incognito window.")
    print("  4. After joining, go to Tokens -> Mint token for your MCP agent")
    print(f"     and point your MCP client at {origin}/mcp.\n", flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.host not in LOOPBACK_HOSTS and (args.free_registration or args.test_clock):
        parser.error("Use a loopback host with --free-registration or --test-clock")

    if args.build or not (DIST_DIR / "index.html").is_file():
        build_web_ui()

    env_admin = os.environ.get("AVGRS_ADMIN_TOKEN")
    env_secret = os.environ.get("AVGRS_ASSIGNMENT_SECRET")
    assignment_secret = env_secret.encode() if env_secret else secrets.token_bytes(32)

    def _serve(root: Path, *, persistent: bool) -> None:
        db_path = root / "avgrs.sqlite3"
        blob_root = root / "blobs"
        reopening = persistent and db_path.exists()
        if reopening and not env_admin:
            print(
                f"Existing lab DB found at {db_path}.\n"
                "Set AVGRS_ADMIN_TOKEN to the owner token used when it was created.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        admin_token = env_admin or secrets.token_urlsafe(24)
        app = build_app(
            db_path=db_path,
            blob_root=blob_root,
            admin_token=admin_token,
            assignment_secret=assignment_secret,
            enable_free_registration=args.free_registration,
            enable_test_clock=args.test_clock,
            auto_approve=args.auto_approve,
        )
        host_for_url = f"[{args.host}]" if ":" in args.host else args.host
        origin = f"http://{host_for_url}:{args.port}"
        label = str(root) if persistent else f"{root} (temporary, deleted on exit)"
        _print_banner(
            origin=origin,
            storage_label=label,
            admin_token=admin_token,
            generated_admin=env_admin is None,
            reopening=reopening,
        )
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")

    if args.name is not None:
        lab_root = EXPERIMENTS_DIR / args.name
        lab_root.mkdir(parents=True, exist_ok=True)
        _serve(lab_root, persistent=True)
    else:
        with TemporaryDirectory(prefix="avgrs-invite-lab-") as tmp:
            _serve(Path(tmp), persistent=False)


if __name__ == "__main__":
    main()
