"""Run AVGRS from a checkout or the mounted agent workspace."""

import argparse
import json
import sys
from importlib import import_module
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BACKENDS = ("codex", "agy", "api")
COMMANDS = {
    "run": "Run bounded research pipelines",
    "resume": "Resume interrupted experiments without starting fresh proposals",
    "check": "Check authentication or run billable API capability checks",
    "synthesize": "Consume ready synthesis jobs once or with --watch",
    "status": "Print a read-only dashboard snapshot as JSON",
    "dashboard": "Serve the local dashboard",
    "report": "Write an offline HTML report",
}


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="avgrs", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="\n".join(f"  {name:12} {text}" for name, text in COMMANDS.items())
        + "\n\nUse avgrs run --backend {codex,agy,api} --help for backend options.",
    )
    parser.add_argument("command", choices=COMMANDS)
    command = parser.parse_args(args[:1]).command
    rest = args[1:]
    package = __package__ or "tools"
    if command in {"dashboard", "report"}:
        return import_module(f"{package}.{command}").main(rest)

    if command == "status":
        dashboard = import_module(f"{package}.dashboard")
        status = argparse.ArgumentParser(prog="avgrs status", description=COMMANDS[command])
        status.add_argument("--workspace", type=Path)
        options = status.parse_args(rest)
        print(json.dumps(dashboard.snapshot(dashboard.load_config(options.workspace)), indent=2))
        return 0

    # Load only the requested transport. AGY and Codex do not need the API client.
    help_only = rest in (["--help"], ["-h"])
    selector = argparse.ArgumentParser(
        prog=f"avgrs {command}", description=COMMANDS[command],
        allow_abbrev=False, add_help=help_only,
        epilog=f"Use avgrs {command} --backend NAME --help for all options.",
    )
    selector.add_argument("--backend", choices=BACKENDS, required=True, action="append")
    selected, remaining = selector.parse_known_args(rest)
    if len(selected.backend) != 1:
        selector.error("Choose exactly one --backend")
    launcher = import_module(f"{package}.{selected.backend[0]}_workflow")
    return launcher.main(remaining, command=command)


if __name__ == "__main__":
    raise SystemExit(main())
