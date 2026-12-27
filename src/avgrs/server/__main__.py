"""Run the reference AVGRS HTTP server with python -m avgrs.server."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence

from .app import ServerConfig, create_app


def parse_cors_origins(raw_values: Sequence[str] | None) -> tuple[str, ...]:
    """Parse repeatable and/or comma-separated `--cors-origins` flags."""
    if not raw_values:
        return ()
    seen: list[str] = []
    for raw in raw_values:
        for item in raw.split(","):
            origin = item.strip()
            if origin and origin not in seen:
                seen.append(origin)
    return tuple(seen)


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for `python -m avgrs.server`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default="avgrs.sqlite3")
    parser.add_argument("--blob-root", default="avgrs_blobs")
    parser.add_argument("--test-clock", action="store_true")
    parser.add_argument("--mcp", action="store_true")
    parser.add_argument("--auto-approve", action="store_true")
    parser.add_argument("--sqlite-auth", action="store_true")
    parser.add_argument(
        "--beta",
        action="store_true",
        help="Use the isolated single-worker private beta profile",
    )
    parser.add_argument("--enable-free-registration", action="store_true")
    parser.add_argument("--allow-unauthenticated-dev", action="store_true")
    parser.add_argument(
        "--conformance-tokens",
        action="store_true",
        help="Use the documented local test actors",
    )
    parser.add_argument(
        "--cors-origins",
        action="append",
        default=[],
        help="Allowed CORS origins (comma-separated or repeatable)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Configure adapters and start Uvicorn."""
    import uvicorn

    parser = build_parser()
    parser.set_defaults(db_path=None, blob_root=None)
    args = parser.parse_args(argv)
    if args.host not in {"localhost", "127.0.0.1", "::1"} and (
        args.allow_unauthenticated_dev
        or args.conformance_tokens
        or args.test_clock
        or args.enable_free_registration
    ):
        parser.error("Use a loopback host for development and test modes")
    assignment = os.environ.get("AVGRS_ASSIGNMENT_SECRET", "")
    if args.beta and (
        not assignment.isascii() or not assignment.isprintable() or " " in assignment
    ):
        parser.error("Beta requires an ASCII assignment secret")
    config = ServerConfig(
        beta=args.beta,
        db_path=args.db_path
        if args.db_path is not None
        else ("/data/avgrs.sqlite3" if args.beta else "avgrs.sqlite3"),
        blob_root=args.blob_root
        if args.blob_root is not None
        else ("/data/blobs" if args.beta else "avgrs_blobs"),
        enable_test_clock=args.test_clock,
        enable_mcp=args.mcp,
        use_sqlite_auth=args.sqlite_auth,
        enable_free_registration=args.enable_free_registration,
        assignment_secret=assignment.encode() or None,
        auto_approve_directions=args.auto_approve,
        allow_unauthenticated_dev=args.allow_unauthenticated_dev,
        conformance_tokens=args.conformance_tokens,
        cors_origins=parse_cors_origins(args.cors_origins),
    )
    if args.beta:
        try:
            app = create_app(config=config)
        except ValueError as exc:
            parser.error(str(exc))
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            workers=1,
            access_log=False,
            proxy_headers=False,
            reload=False,
        )
    else:
        uvicorn.run(create_app(config=config), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
