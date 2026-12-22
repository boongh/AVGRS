#!/usr/bin/env bash
# AVGRS command & configuration reference helper (uncluttered, section-filtered).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WORKSPACE_DIR="${AVGRS_WORKSPACE:-$SCRIPT_DIR}"

USE_COLOR=auto
USE_PAGER=0
COMPACT=0
SHOW_LIVE_ONLY=0
SECTIONS=()

usage() {
  cat <<'EOF'
Usage: ./avgrs-help.sh [OPTIONS] [SECTION...]

Display AVGRS entry points, CLI flags, and config.yaml values without clutter.
With no SECTION, prints a short overview + quick-start commands.

Sections (pass one or more):
  overview   Short map of all entry points (default)
  api        OpenRouter / Chat Completions launcher (tools/api_workflow.py)
  codex      Codex App Server launcher (tools/codex_workflow.py)
  agy        Antigravity ACP launcher (tools/agy_workflow.py)
  batch      Shared batch, scheduling, model-override & synthesis-handoff flags
  daemon     Host GPU daemon, Docker build & disposable runner (hidden_benchmark)
  ops        Dashboard, HTML report, init_workspace.sh, token_stats, pytest
  tools      Low-level CLIs (db_cli, worktree_cli, submit_benchmark, etc.)
  config     config.yaml schema, reasoning levels, and current live settings

Options:
  -a, --all            Show all sections
  -c, --compact        Ultra-brief one-line-per-entry-point cheat sheet
  -l, --live           Show only current live values from tools/config.yaml
  -p, --pager          Pipe output through $PAGER (default: less -R)
  -w, --workspace DIR  Override avgrs_workspace path (default: script directory)
      --no-color       Disable ANSI colors (also respects NO_COLOR / non-TTY)
  -h, --help           Show this help message

Examples:
  ./avgrs-help.sh                  # Uncluttered quick overview
  ./avgrs-help.sh api              # OpenRouter options + active API config
  ./avgrs-help.sh codex batch      # Codex flags + shared batch options
  ./avgrs-help.sh config           # Full config reference + live values
  ./avgrs-help.sh -a -p            # Browse everything in a pager
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    -a|--all)
      SECTIONS=(api codex agy batch daemon ops tools config)
      shift
      ;;
    -c|--compact)
      COMPACT=1
      shift
      ;;
    -l|--live)
      SHOW_LIVE_ONLY=1
      shift
      ;;
    -p|--pager)
      USE_PAGER=1
      shift
      ;;
    -w|--workspace)
      if [[ $# -lt 2 ]]; then
        echo "Error: --workspace requires a directory path" >&2
        exit 2
      fi
      WORKSPACE_DIR="$2"
      shift 2
      ;;
    --no-color)
      USE_COLOR=never
      shift
      ;;
    -*)
      echo "Unknown option: $1 (try --help)" >&2
      exit 2
      ;;
    *)
      case "$1" in
        overview|api|openrouter|codex|agy|antigravity|batch|launchers|daemon|host|gpu|ops|dashboard|report|tools|cli|config|cfg)
          SECTIONS+=("$1")
          ;;
        *)
          echo "Unknown section: $1 (valid: overview api codex agy batch daemon ops tools config)" >&2
          exit 2
          ;;
      esac
      shift
      ;;
  esac
done

# Configure color output cleanly.
if [[ "$USE_COLOR" == "auto" ]]; then
  if [[ -t 1 && -z "${NO_COLOR:-}" ]] || [[ "$USE_PAGER" -eq 1 && -z "${NO_COLOR:-}" ]]; then
    USE_COLOR=always
  else
    USE_COLOR=never
  fi
fi

if [[ "$USE_COLOR" == "always" ]]; then
  C_BOLD=$'\033[1m'
  C_DIM=$'\033[2m'
  C_CYAN=$'\033[36m'
  C_GREEN=$'\033[32m'
  C_YELLOW=$'\033[33m'
  C_BLUE=$'\033[34m'
  C_RESET=$'\033[0m'
else
  C_BOLD=""
  C_DIM=""
  C_CYAN=""
  C_GREEN=""
  C_YELLOW=""
  C_BLUE=""
  C_RESET=""
fi

CONFIG_FILE="$WORKSPACE_DIR/tools/config.yaml"

hdr() {
  printf "\n%s=== %s ===%s\n" "${C_BOLD}${C_CYAN}" "$1" "${C_RESET}"
}

subhdr() {
  printf "\n%s%s%s\n" "${C_BOLD}${C_YELLOW}" "$1" "${C_RESET}"
}

cmd_line() {
  printf "  %s%-50s%s %s\n" "${C_GREEN}" "$1" "${C_RESET}" "$2"
}

opt_line() {
  printf "  %s%-38s%s %s\n" "${C_BLUE}" "$1" "${C_RESET}" "$2"
}

find_python() {
  if command -v python3 >/dev/null 2>&1; then
    echo "python3"
  elif command -v python >/dev/null 2>&1; then
    echo "python"
  elif [[ -x "$REPO_ROOT/.venv/Scripts/python.exe" ]]; then
    echo "$REPO_ROOT/.venv/Scripts/python.exe"
  elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    echo "$REPO_ROOT/.venv/bin/python"
  else
    echo ""
  fi
}

# Print formatted live config values from avgrs_workspace/tools/config.yaml.
print_live_config() {
  local filter="${1:-all}"
  if [[ ! -f "$CONFIG_FILE" ]]; then
    printf "  %s(config.yaml not found at %s)%s\n" "${C_DIM}" "$CONFIG_FILE" "${C_RESET}"
    return
  fi

  local py
  py="$(find_python)"
  if [[ -z "$py" ]]; then
    printf "  %s(python not found; showing raw config file: %s)%s\n" "${C_DIM}" "$CONFIG_FILE" "${C_RESET}"
    sed 's/^/  /' "$CONFIG_FILE"
    return
  fi

  "$py" - "$WORKSPACE_DIR" "$filter" <<'PYEOF'
import sys
from pathlib import Path

ws = Path(sys.argv[1]).resolve()
flt = sys.argv[2]
sys.path.insert(0, str(ws))
try:
    from tools._common import load_config
    cfg = load_config(ws)
except Exception as exc:
    print(f"  (failed to load config.yaml: {exc})")
    sys.exit(0)

ROLES = ("researcher", "worker", "verifier", "synthesizer")

def fmt_map(d, *, drop_legacy_tiers=False):
    if not isinstance(d, dict) or not d:
        return "(none)"
    items = d
    if drop_legacy_tiers and any(r in d for r in ROLES):
        items = {k: v for k, v in d.items() if k not in ("pro", "flash")}
    return ", ".join(f"{k}={v if v is not None else 'null'}" for k, v in items.items())

def print_roles(label, d, *, drop_legacy_tiers=False):
    if not isinstance(d, dict) or not d:
        print(f"  {label:<18}: (none)")
        return
    text = fmt_map(d, drop_legacy_tiers=drop_legacy_tiers)
    if len(text) <= 78:
        print(f"  {label:<18}: {text}")
    else:
        print(f"  {label:<18}:")
        items = d
        if drop_legacy_tiers and any(r in d for r in ROLES):
            items = {k: v for k, v in d.items() if k not in ("pro", "flash")}
        for k, v in items.items():
            print(f"    {k:<12} = {v if v is not None else 'null'}")

if flt in ("all", "api"):
    print_roles("api_models", cfg.get("api_models"))
    print_roles("api_base_urls", cfg.get("api_base_urls"))
    print_roles("api_key_envs", cfg.get("api_key_envs"))
    print(f"  {'api_max_tokens':<24}: {cfg.get('api_max_tokens', 8192)}")
    print(f"  {'api_request_timeout_sec':<24}: {cfg.get('api_request_timeout_sec', 300)}")
if flt in ("all", "codex"):
    print_roles("codex_models", cfg.get("codex_models"), drop_legacy_tiers=True)
if flt in ("all", "agy"):
    print_roles("agy_models", cfg.get("agy_models"), drop_legacy_tiers=True)
if flt in ("all", "api", "codex", "agy"):
    print_roles("reasoning_effort", cfg.get("reasoning_effort"), drop_legacy_tiers=True)
if flt == "all":
    print(f"  {'default_max_tier':<18}: {cfg.get('default_max_tier')}   max_worker_attempts: {cfg.get('max_worker_attempts')}   heartbeat_ttl_sec: {cfg.get('heartbeat_ttl_sec')}")
    print(f"  {'vram_cap_fraction':<18}: {cfg.get('vram_cap_fraction')}   min_steps_per_sec: {cfg.get('min_steps_per_sec')}   tier_timeout_sec: {fmt_map(cfg.get('tier_timeout_sec'))}")
    print(f"  {'container_runtime':<18}: {cfg.get('container_runtime')}   gpu_image: {cfg.get('gpu_image')}")
    print(f"  {'workspace_root':<18}: {cfg.get('workspace_root')}")
PYEOF
}

section_compact() {
  hdr "AVGRS Command Cheat Sheet"
  subhdr "Host & Ops (run from repo root unless noted)"
  cmd_line "python3 -m hidden_benchmark.daemon --data-dir DIR" "Start host GPU benchmark daemon"
  cmd_line "python3 -m hidden_benchmark.daemon --synthetic --once" "Single synthetic queue smoke pass"
  cmd_line "python3 avgrs_workspace/tools/dashboard.py" "Live web UI at http://127.0.0.1:8765"
  cmd_line "python3 tools/report.py" "Offline HTML report (from avgrs_workspace/)"
  cmd_line "bash tools/init_workspace.sh" "Init inner git repo (from avgrs_workspace/)"
  cmd_line "python3 -m pytest tests/" "Run test suite (from repo root)"
  subhdr "Workspace CLI (or python3 tools/cli.py in avgrs_workspace/)"
  cmd_line "avgrs run --backend codex --goal \"...\"" "Choose codex, agy (ACP), or api"
  cmd_line "avgrs resume --backend agy" "Recover interrupted work without filling spare slots"
  cmd_line "avgrs synthesize --backend codex --watch" "Consume queued results"
  cmd_line "avgrs status" "Read a dashboard snapshot"
  subhdr "Standalone launchers (run from avgrs_workspace/)"
  cmd_line "python3 tools/api_workflow.py --goal \"...\"" "Run batch via OpenRouter / compatible API"
  cmd_line "python3 tools/codex_workflow.py --goal \"...\"" "Run batch via Codex App Server"
  cmd_line "python3 tools/agy_workflow.py --goal \"...\"" "Run batch via Antigravity ACP"
  opt_line "--rounds N" "Run N complete batches with any launcher (default: 1)"
  subhdr "Inspect Details"
  printf "  ./avgrs-help.sh <section>   Sections: api | codex | agy | batch | daemon | ops | tools | config\n"
}

section_overview() {
  hdr "AVGRS Entry Points Overview"
  printf "  %sWorkspace:%s %s\n" "${C_DIM}" "${C_RESET}" "$WORKSPACE_DIR"
  printf "  %sConfig   :%s %s\n" "${C_DIM}" "${C_RESET}" "$CONFIG_FILE"

  subhdr "1. Research Batch Launchers (run inside avgrs_workspace/)"
  cmd_line "avgrs run --backend {codex,agy,api} --goal \"...\"" "Use one backend per invocation"
  cmd_line "python3 tools/cli.py --help" "Workspace CLI without installation"
  cmd_line "python3 tools/api_workflow.py" "OpenRouter or compatible Chat Completions API"
  cmd_line "python3 tools/codex_workflow.py" "Local Codex App Server (requires: codex login)"
  cmd_line "python3 tools/agy_workflow.py" "Antigravity CLI over ACP (requires: agy acp --login)"
  printf "  %sQuick flags:%s --goal \"...\" --batch-size 3 --rounds 5 --require-daemon\n" "${C_DIM}" "${C_RESET}"
  printf "  %sHandoff    :%s --detach-benchmark | --synthesis-only | --watch-synthesis\n" "${C_DIM}" "${C_RESET}"

  subhdr "2. Host GPU Benchmark & Live Monitoring (run from repo root)"
  cmd_line "python3 -m hidden_benchmark.daemon --data-dir DIR" "Host GPU queue worker (--synthetic for smoke test)"
  cmd_line "python3 avgrs_workspace/tools/dashboard.py" "Live UI: /  /telemetry  /token-stats (port 8765)"
  cmd_line "python3 avgrs_workspace/tools/report.py" "Generate offline HTML status report"
  cmd_line "python3 -m pytest tests/" "Run repository test suite"

  subhdr "3. Drill Down Without Clutter"
  printf "  ./avgrs-help.sh %sapi%s      OpenRouter flags, env vars & active API settings\n" "${C_CYAN}" "${C_RESET}"
  printf "  ./avgrs-help.sh %scodex%s    Codex flags & models      | ./avgrs-help.sh %sagy%s     Antigravity ACP\n" "${C_CYAN}" "${C_RESET}" "${C_CYAN}" "${C_RESET}"
  printf "  ./avgrs-help.sh %sbatch%s    Shared batch/model flags  | ./avgrs-help.sh %sdaemon%s  GPU daemon & runner\n" "${C_CYAN}" "${C_RESET}" "${C_CYAN}" "${C_RESET}"
  printf "  ./avgrs-help.sh %sops%s      Dashboard/report/init/db  | ./avgrs-help.sh %stools%s   Low-level CLIs\n" "${C_CYAN}" "${C_RESET}" "${C_CYAN}" "${C_RESET}"
  printf "  ./avgrs-help.sh %sconfig%s   config.yaml schema + live | ./avgrs-help.sh %s-a -p%s   Everything in pager\n" "${C_CYAN}" "${C_RESET}" "${C_CYAN}" "${C_RESET}"
}

section_batch() {
  hdr "Shared Batch Options (api_workflow / codex_workflow / agy_workflow)"
  subhdr "Core Run Options"
  opt_line "--goal TEXT" "Override goal_file from tools/config.yaml for this run"
  opt_line "--workspace PATH" "Path to avgrs_workspace (default: parent of tools/)"
  opt_line "--batch-size N" "Experiments per batch (default: 3)"
  opt_line "--rounds N" "Run N batches, waiting for synthesis and cleanup between batches (positive integer, default: 1)"
  opt_line "--ucb-c FLOAT" "Override selector UCB exploration weight (>= 0)"
  opt_line "--max-parallel N" "Max concurrent agent role tasks (default: 3)"
  opt_line "--agent-timeout-sec FLOAT" "Time budget per role call in seconds (default: 1800)"

  subhdr "Daemon & Reporting"
  opt_line "--require-daemon" "Fail preflight if host daemon heartbeat is missing/stale"
  opt_line "--poll-sec FLOAT" "Daemon/benchmark polling interval in sec (default: 5)"
  opt_line "--poll-timeout-sec FLOAT" "Benchmark wait timeout in sec (default: 3600)"
  opt_line "--report" "Generate offline HTML report when batch finishes"

  subhdr "Model Overrides (precedence: role flag > tier flag > --model > config.yaml)"
  opt_line "--model MODEL" "Override model for all four roles"
  opt_line "--pro-model MODEL" "Override researcher, verifier, and synthesizer"
  opt_line "--flash-model MODEL" "Override worker"
  opt_line "--researcher-model MODEL" "Override researcher only"
  opt_line "--worker-model MODEL" "Override worker only"
  opt_line "--verifier-model MODEL" "Override verifier only"
  opt_line "--synthesizer-model MODEL" "Override synthesizer only"

  subhdr "Benchmark / Synthesis Handoff (mutually exclusive)"
  opt_line "--detach-benchmark" "Exit after queuing GPU jobs (consume later)"
  opt_line "--synthesis-only" "Drain currently ready synthesis jobs and exit"
  opt_line "--watch-synthesis" "Keep polling & consuming ready synthesis jobs"
}

section_api() {
  hdr "OpenRouter & Compatible API Entry Point (tools/api_workflow.py)"
  printf "  %sRun from avgrs_workspace/:%s python3 tools/api_workflow.py --goal \"...\" --require-daemon\n" "${C_DIM}" "${C_RESET}"

  subhdr "API-Specific Options (+ all shared batch flags; see: ./avgrs-help.sh batch)"
  opt_line "--check-models" "Run billable capability probes only (tools + strict JSON)"
  opt_line "--model MODEL" "Override configured model for all roles"
  opt_line "--base-url URL" "Override base URL for all roles (default: OpenRouter)"
  opt_line "--api-key-env NAME" "Override env var name holding key (OpenRouter: OPENROUTER_API_KEY)"
  opt_line "--zdr" "Request OpenRouter zero-data-retention routing (OpenRouter only)"
  opt_line "--max-tokens N" "Max output tokens/request (overrides config api_max_tokens)"
  opt_line "--request-timeout-sec FLOAT" "HTTP timeout per API call in sec (overrides api_request_timeout_sec; default: 300)"

  subhdr "Environment Variables"
  opt_line "OPENROUTER_API_KEY" "Default key for roles routed to https://openrouter.ai/api/v1"
  opt_line "OPENROUTER_MODEL" "Last-resort fallback model for OpenRouter roles if unset"
  opt_line "<custom key env>" "Set via config.yaml api_key_envs.<role> or --api-key-env"

  subhdr "Active API Config (from tools/config.yaml)"
  print_live_config api

  subhdr "Examples"
  printf "  python3 tools/api_workflow.py --check-models\n"
  printf "  python3 tools/api_workflow.py --goal \"Test bounded replay\" --batch-size 1 --rounds 5 --require-daemon\n"
  printf "  python3 tools/api_workflow.py --goal \"Test replay\" --max-parallel 3 --zdr\n"
}

section_codex() {
  hdr "Codex App Server Entry Point (tools/codex_workflow.py)"
  printf "  %sAuth once:%s codex login    %sRun from avgrs_workspace/:%s python3 tools/codex_workflow.py ...\n" "${C_DIM}" "${C_RESET}" "${C_DIM}" "${C_RESET}"

  subhdr "Codex-Specific Options (+ all shared batch flags; see: ./avgrs-help.sh batch)"
  opt_line "--check-auth" "Verify ChatGPT OAuth session without running a batch"
  opt_line "--model MODEL" "Override configured Codex model for all roles"
  opt_line "--codex-bin PATH" "Path to codex executable (default: codex)"

  subhdr "Active Codex Config (from tools/config.yaml)"
  print_live_config codex

  subhdr "Examples"
  printf "  python3 tools/codex_workflow.py --check-auth\n"
  printf "  python3 tools/codex_workflow.py --goal \"Test bounded replay\" --rounds 5 --require-daemon\n"
  printf "  python3 tools/codex_workflow.py --goal \"Test replay\" --detach-benchmark\n"
  printf "  python3 tools/codex_workflow.py --watch-synthesis\n"
}

section_agy() {
  hdr "Antigravity ACP Entry Point (tools/agy_workflow.py)"
  printf "  %sAuth once:%s agy acp --login    %sRun from avgrs_workspace/:%s python3 tools/agy_workflow.py ...\n" "${C_DIM}" "${C_RESET}" "${C_DIM}" "${C_RESET}"

  subhdr "Antigravity-Specific Options (+ all shared batch flags; see: ./avgrs-help.sh batch)"
  opt_line "--check-auth" "Open & verify an ACP session without running a batch"
  opt_line "--model MODEL" "Override configured ACP model for all roles"
  opt_line "--agy-bin PATH" "Path to agy executable (default: agy)"

  subhdr "Active Antigravity Config (from tools/config.yaml)"
  print_live_config agy

  subhdr "Examples"
  printf "  python3 tools/agy_workflow.py --check-auth\n"
  printf "  python3 tools/agy_workflow.py --goal \"Test bounded replay\" --rounds 5 --require-daemon\n"
}

section_daemon() {
  hdr "Host GPU Daemon & Benchmark Runner (hidden_benchmark)"
  subhdr "1. Build GPU Benchmark Image (from repo root)"
  printf "  docker build -f hidden_benchmark/Dockerfile.gpu -t avgrs-gpu-bench:latest hidden_benchmark\n"

  subhdr "2. Host Daemon: python3 -m hidden_benchmark.daemon"
  opt_line "--data-dir PATH" "Real dataset dir (MNIST/raw, cifar-10-batches-py, cifar-100-python)"
  opt_line "--synthetic" "Synthetic smoke-test mode (mutually exclusive with --data-dir)"
  opt_line "--workspace PATH" "Path to avgrs_workspace (default: ./avgrs_workspace)"
  opt_line "--once" "Drain pending queue once and exit"
  opt_line "--poll-interval SEC" "Queue polling sleep in seconds (default: 2.0)"
  opt_line "--max-jobs N" "Stop after processing at most N jobs"

  subhdr "3. Disposable Runner: python3 -m hidden_benchmark.runner"
  opt_line "--exp-id ID" "Experiment ID (required)"
  opt_line "--data-dir PATH | --synthetic" "Required data source"
  opt_line "--commit-hash, --commit HASH" "Pinned commit hash (default: unknown)"
  opt_line "--candidate PATH" "Candidate file path (default: /candidate/candidate.py)"
  opt_line "--output PATH" "Telemetry JSON path (default: /out/telemetry.json)"
  opt_line "--hparams JSON" "JSON dict of hyperparameters (default: {})"
  opt_line "--device DEV" "Torch device override (e.g. cuda:0, cpu)"
  opt_line "--max-tier N" "Highest tier to evaluate: 1..3 (default: 3)"
  opt_line "--vram-cap FLOAT" "VRAM cap fraction (default: 0.25)"
  opt_line "--min-steps-per-sec FLOAT" "Throughput guardrail (default: 1.0)"
}

section_ops() {
  hdr "Operations, Dashboard, Reports & Tests"
  subhdr "Live Dashboard (from repo root or anywhere)"
  cmd_line "python3 avgrs_workspace/tools/dashboard.py" "Serve UI on http://127.0.0.1:8765"
  opt_line "--workspace PATH" "Follow a specific avgrs_workspace"
  opt_line "--port PORT" "Loopback port 1..65535 (default: 8765)"
  printf "  %sRoutes:%s / (graph & queue)  |  /telemetry (curves)  |  /token-stats (usage)\n" "${C_DIM}" "${C_RESET}"
  printf "  %sSSH   :%s ssh -N -L 8765:127.0.0.1:8765 user@research-host\n" "${C_DIM}" "${C_RESET}"

  subhdr "Offline HTML Report (from avgrs_workspace/)"
  cmd_line "python3 tools/report.py" "Write state/reports/avgrs_report_<ts>.html"
  opt_line "--workspace PATH" "Override avgrs_workspace root"
  opt_line "--out PATH" "Write HTML to explicit file path"

  subhdr "Workspace Setup, Token Preview & Repo Tests"
  cmd_line "bash tools/init_workspace.sh [DIR]" "Init inner git repo (env: AVGRS_GIT_USER_NAME/EMAIL)"
  cmd_line "python3 -m tools.token_stats [--workspace DIR]" "Seed synthetic token preview rows (run in avgrs_workspace/)"
  cmd_line "python3 -m pytest tests/" "Run full repository test suite (from repo root)"
}

section_tools() {
  hdr "Low-Level Workspace CLIs (run from avgrs_workspace/)"
  subhdr "tools/db_cli.py [--workspace PATH] [--db PATH] <subcommand>"
  printf "  init | propose | add-lit | link-lit | add-edge | finalize | search | context |\n"
  printf "  get | list | bind-session | inc-attempt | reopen-for-revision | set-status |\n"
  printf "  get-html-cache | put-html-cache | list-html-cache\n"
  printf "  %sTip:%s python3 tools/db_cli.py <subcommand> --help\n" "${C_DIM}" "${C_RESET}"

  subhdr "tools/worktree_cli.py [--workspace PATH] <subcommand>"
  opt_line "create --exp-id ID" "[--hypothesis-file F] [--hypothesis-text T] [--base-ref HEAD] [--session-id S]"
  opt_line "export-diff | diff --exp-id ID" "[--out FILE] [--base-ref HEAD] [--commit]"
  opt_line "cleanup --exp-id ID" "Remove sibling worktree and branch"
  opt_line "list" "List active git worktrees"

  subhdr "tools/submit_benchmark.py"
  opt_line "--exp-id ID (req)" "[--hparams '{}'] [--max-tier N] [--candidate-path P] [--approved-commit H]"
  opt_line " " "[--batch-id ID] [--force] [--workspace DIR]"

  subhdr "tools/selector.py & tools/synthesis_queue.py"
  opt_line "selector.py" "[--batch-size 3] [--ucb-c FLOAT] [--workspace DIR] [--db PATH]"
  opt_line "synthesis_queue.py" "{ready|claim|renew|release|save|finish} [keys...]"

  subhdr "Literature & Docs Helpers"
  opt_line "external_search.py --query Q" "[--sources arxiv,techrxiv,semantic_scholar,openalex,europe_pmc,crossref] [--limit 5] [--timeout 15.0]"
  opt_line "html_fetch.py [--url URL | urls...]" "[--max-chars 50000] [--timeout 20.0] [--force-refresh] [--cache-dir DIR]"
}

section_config() {
  hdr "Configuration Reference ($CONFIG_FILE)"
  subhdr "Current Live Values"
  print_live_config all

  subhdr "Model & Routing Keys (per-role: researcher, worker, verifier, synthesizer)"
  opt_line "codex_models.<role>" "Codex model IDs (also accepts legacy pro/flash keys)"
  opt_line "agy_models.<role>" "Antigravity ACP model IDs/labels; null = backend default"
  opt_line "api_models.<role>" "OpenRouter or custom endpoint model IDs"
  opt_line "api_base_urls.<role>" "Base URL per role (default: https://openrouter.ai/api/v1)"
  opt_line "api_key_envs.<role>" "Env var name for key; null = OPENROUTER_API_KEY on OpenRouter"
  opt_line "api_max_tokens" "Max output tokens per API request (overridden by --max-tokens)"
  opt_line "api_request_timeout_sec" "HTTP timeout per API request in seconds (overridden by --request-timeout-sec)"

  subhdr "Reasoning Effort (reasoning_effort.<role>)"
  printf "  Shared across Codex, Antigravity ACP, and API. Set %snull%s for backend default.\n" "${C_BOLD}" "${C_RESET}"
  printf "  OpenRouter / unified effort levels:\n"
  printf "    %snone%s (off)  |  %sminimal%s (~10%%)  |  %slow%s (~20%%)  |  %smedium%s (~50%%)\n" "${C_GREEN}" "${C_RESET}" "${C_GREEN}" "${C_RESET}" "${C_GREEN}" "${C_RESET}" "${C_GREEN}" "${C_RESET}"
  printf "    %shigh%s (~80%%) |  %sxhigh%s (~95%%)    |  %smax%s (~95%%)\n" "${C_GREEN}" "${C_RESET}" "${C_GREEN}" "${C_RESET}" "${C_GREEN}" "${C_RESET}"
  printf "  %sNote:%s Legacy pro/flash mappings and api_reasoning_effort / agy_reasoning_effort still load.\n" "${C_DIM}" "${C_RESET}"

  subhdr "Benchmark, Guardrail & Path Keys"
  opt_line "default_max_tier" "Highest benchmark tier (1=Split-MNIST, 2=CIFAR-10, 3=CIFAR-100)"
  opt_line "tier_timeout_sec.{1,2,3}" "Per-tier container timeout in seconds"
  opt_line "vram_cap_fraction" "GPU memory cap fraction (default: 0.25)"
  opt_line "min_steps_per_sec" "Minimum training throughput guardrail (default: 1.0)"
  opt_line "max_worker_attempts" "Stop-hook retry cap per experiment (default: 5)"
  opt_line "heartbeat_ttl_sec" "Daemon liveness TTL in seconds (default: 120)"
  opt_line "container_runtime / gpu_image" "Docker binary & image tag for hidden_benchmark"
  opt_line "AVGRS_WORKSPACE (env)" "Overrides workspace root resolution across tools"
}

render() {
  if [[ "$SHOW_LIVE_ONLY" -eq 1 ]]; then
    hdr "Live Config ($CONFIG_FILE)"
    print_live_config all
    return
  fi
  if [[ "$COMPACT" -eq 1 ]]; then
    section_compact
    return
  fi
  if [[ ${#SECTIONS[@]} -eq 0 ]]; then
    section_overview
    return
  fi

  local seen=" "
  local sec canonical
  for sec in "${SECTIONS[@]}"; do
    case "$sec" in
      api|openrouter) canonical="api" ;;
      agy|antigravity) canonical="agy" ;;
      batch|launchers) canonical="batch" ;;
      daemon|host|gpu) canonical="daemon" ;;
      ops|dashboard|report) canonical="ops" ;;
      tools|cli) canonical="tools" ;;
      config|cfg) canonical="config" ;;
      *) canonical="$sec" ;;
    esac
    if [[ "$seen" == *" $canonical "* ]]; then
      continue
    fi
    seen+="$canonical "
    "section_$canonical"
  done
}

if [[ "$USE_PAGER" -eq 1 ]]; then
  PAGER_BIN="${PAGER:-less -R}"
  # shellcheck disable=SC2086
  render | $PAGER_BIN
else
  render
fi
