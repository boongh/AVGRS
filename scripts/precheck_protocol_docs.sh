#!/usr/bin/env bash
# Orca ADE precheck for daily docs/protocol/ upkeep automation.
# Exit 0 -> launch the upkeep agent.
# Exit 1 -> skip the run (zero tokens spent).
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

changelog="docs/protocol/CHANGELOG.md"
if [ ! -f "$changelog" ]; then
  echo "Precheck trigger: missing ${changelog}."
  exit 0
fi

# 1. Never wake the agent when docs/protocol/ already has uncommitted local edits.
if [ -n "$(git status --short -- docs/protocol/)" ]; then
  echo "Precheck skip: uncommitted local edits exist in docs/protocol/."
  exit 1
fi

# 2. Extract and validate the canonical sync cursor on line 1 of CHANGELOG.md.
cursor=$(sed -n '1s/^<!-- last-reviewed-commit: \([0-9a-f]\{7,64\}\) -->$/\1/p' "$changelog")
if [ -z "$cursor" ] || ! git cat-file -e "${cursor}^{commit}" 2>/dev/null; then
  echo "Precheck trigger: missing or invalid last-reviewed-commit cursor in ${changelog}."
  exit 0
fi

# 3. Check watched paths since cursor (intentionally excluding docs/protocol/).
changed=$(git log --oneline "${cursor}..HEAD" -- \
  src/avgrs/ \
  tests/core/ \
  tests/conformance/ \
  tests/server/ \
  tests/service/ \
  tests/client/ \
  tests/v02/ \
  tests/v021/ \
  tests/v023/ \
  tests/test_observability_api.py \
  AVGRS-Client-Server-Architecture-Plan.md \
  docs/archive/AVGRS-Swarm-Lab-Log.md \
  scripts/mcp_lab.py \
  pyproject.toml \
  web/package.json \
  web/src/)

if [ -n "$changed" ]; then
  count=$(printf '%s\n' "$changed" | wc -l | tr -d ' ')
  echo "Precheck trigger: ${count} watched commit(s) since ${cursor:0:7}."
  exit 0
fi

# 4. If src/avgrs/protocol/ is clean, also verify OpenAPI parity holds.
if [ -z "$(git status --short -- src/avgrs/protocol/)" ]; then
  py_bin=".venv/bin/python"
  if [ ! -x "$py_bin" ]; then
    py_bin="python3"
  fi
  if ! "$py_bin" -c "from avgrs.protocol.schemas import build_openapi_spec, load_openapi_spec; assert build_openapi_spec() == load_openapi_spec()" 2>/dev/null; then
    echo "Precheck trigger: OpenAPI parity check failed."
    exit 0
  fi
fi

echo "Precheck skip: no watched changes since ${cursor:0:7} and OpenAPI parity holds."
exit 1
