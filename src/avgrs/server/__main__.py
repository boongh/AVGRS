"""Run the reference AVGRS HTTP server with python -m avgrs.server."""

import argparse

from .app import ServerConfig, create_app


def main() -> None:
    """Configure adapters and start Uvicorn."""
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default="avgrs.sqlite3")
    parser.add_argument("--blob-root", default="avgrs_blobs")
    parser.add_argument("--test-clock", action="store_true")
    parser.add_argument("--mcp", action="store_true")
    parser.add_argument("--auto-approve", action="store_true")
    parser.add_argument("--allow-unauthenticated-dev", action="store_true")
    parser.add_argument(
        "--conformance-tokens",
        action="store_true",
        help="Use the documented local test actors",
    )
    args = parser.parse_args()
    if args.host not in {"localhost", "127.0.0.1", "::1"} and (
        args.allow_unauthenticated_dev or args.conformance_tokens or args.test_clock
    ):
        parser.error("Use a loopback host for development and test modes")
    config = ServerConfig(
        db_path=args.db_path,
        blob_root=args.blob_root,
        enable_test_clock=args.test_clock,
        enable_mcp=args.mcp,
        auto_approve_directions=args.auto_approve,
        allow_unauthenticated_dev=args.allow_unauthenticated_dev,
        conformance_tokens=args.conformance_tokens,
    )
    uvicorn.run(create_app(config=config), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
