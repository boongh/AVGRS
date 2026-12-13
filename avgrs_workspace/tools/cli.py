"""Run AVGRS from a checkout or the mounted agent workspace."""

import argparse
import json
import os
import shutil
import sys
import textwrap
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


def format_help(width: int, *, color: bool = False) -> str:
    """Render a terminal-sized overview without loading a backend or opening state."""
    width = max(32, min(width, 88))
    lines = []

    def heading(title: str) -> None:
        """Separate sections with a rule that fits the available columns."""
        line = title + "  " + "─" * (width - len(title) - 2)
        lines.append(f"\033[1;36m{line}\033[0m" if color else line)

    def row(label: str, description: str) -> None:
        """Stack names above descriptions on small screens."""
        if width < 54:
            lines.append(f"  {label}")
            prefix = indent = "    "
        else:
            prefix = f"  {label:<13}"
            indent = " " * len(prefix)
        lines.append(textwrap.fill(description, width, initial_indent=prefix,
                                   subsequent_indent=indent, break_on_hyphens=False))

    heading("AVGRS")
    lines.append(textwrap.fill("Autonomous Verifier-Gated Research Swarm", width,
                               initial_indent="  ", subsequent_indent="  "))
    lines.append("")
    heading("QUICK START")
    lines.extend([
        "  avgrs status",
        "  avgrs check --backend codex",
    ])
    run = '  avgrs run --backend codex --goal "Test replay"'
    if len(run) + 2 > width:
        lines.extend(["  avgrs run --backend codex \\", '    --goal "Test replay"'])
    else:
        lines.append(run)
    lines[-1] += " \\"
    lines.append("    --rounds 5 --batch-size 3")
    lines.append("")
    heading("RUN SIZE")
    row("--rounds", "Sequential batches (default 1). Each waits for synthesis and cleanup.")
    row("--batch-size", "Slots per round (default 3). Resumed experiments count toward this limit.")
    lines.append(textwrap.fill("The example runs up to 15 slots across 5 rounds.", width,
                               initial_indent="  ", subsequent_indent="  "))
    lines.append("")
    heading("RESEARCH  ·  use --backend")
    for name in ("run", "resume", "check", "synthesize"):
        row(name, COMMANDS[name])
    lines.append("")
    heading("MODEL CAPABILITY CHECK")
    lines.append(textwrap.fill(
        "The API check uses paid requests to test structured output for all four roles "
        "and a researcher tool call. No batch starts.",
        width, initial_indent="  ", subsequent_indent="  ",
    ))
    lines.append("  avgrs check --backend api")
    lines.append("")
    heading("CONNECTION CHECKS")
    lines.append("  avgrs check --backend codex")
    lines.append("  avgrs check --backend agy")
    lines.append(textwrap.fill(
        "Codex checks ChatGPT login. AGY opens an ACP session with the researcher model. "
        "Add --response for a real reply (uses quota), --role worker to select a role, "
        "or --full for all roles. API --response skips the researcher tool test.",
        width, initial_indent="  ", subsequent_indent="  ",
    ))
    lines.append("")
    heading("SYNTHESIS ONLY")
    lines.append(textwrap.fill("Process ready jobs and exit without starting new experiments.", width,
                               initial_indent="  ", subsequent_indent="  "))
    command = "  avgrs synthesize --backend agy"
    lines.append(command)
    lines.append("")
    lines.append(textwrap.fill("Keep polling for new results until Ctrl+C.", width,
                               initial_indent="  ", subsequent_indent="  "))
    watch = command + " --watch"
    if len(watch) <= width:
        lines.append(watch)
    else:
        lines.extend(["  avgrs synthesize \\", "    --backend agy --watch"])
    lines.append("")
    heading("BACKENDS")
    row("codex", "Codex App Server with ChatGPT login")
    row("agy", "Antigravity ACP for Neon. Sign in with agy acp --login")
    row("api", "OpenRouter or a compatible API")
    lines.append("")
    heading("MONITORING")
    for name in ("status", "dashboard", "report"):
        row(name, COMMANDS[name])
    lines.append("")
    heading("MORE HELP")
    lines.extend(["  avgrs help run --backend agy", "  avgrs help dashboard", "  Config in tools/config.yaml"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Show help or dispatch the requested AVGRS command."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args in (["help"], ["--help"], ["-h"], ["help", "--help"]):
        color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb"
        print(format_help(shutil.get_terminal_size().columns, color=color))
        return 0
    parser = argparse.ArgumentParser(prog="avgrs", description=__doc__)
    if args[0] == "help":
        # Accept only help topics and backend names, never execution flags.
        topic = argparse.ArgumentParser(prog="avgrs help")
        topic.add_argument("command", choices=COMMANDS)
        topic.add_argument("--backend", choices=BACKENDS)
        options = topic.parse_args(args[1:])
        args = [options.command]
        if options.backend:
            if options.command in {"status", "dashboard", "report"}:
                topic.error("Monitoring commands do not use a backend")
            args.extend(["--backend", options.backend])
        args.append("--help")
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
