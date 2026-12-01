#!/usr/bin/env bash
# Bootstrap avgrs_workspace/workspace/ as a standalone Git repository for sibling worktrees.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="${1:-$SCRIPT_DIR/../workspace}"

if [ ! -d "$WORKSPACE_DIR" ]; then
  echo "Error: workspace directory not found: $WORKSPACE_DIR" >&2
  exit 1
fi

if [ -e "$WORKSPACE_DIR/.git" ]; then
  echo "Inner git repo already initialized at $WORKSPACE_DIR/.git"
  exit 0
fi

git -C "$WORKSPACE_DIR" init -b main
git -C "$WORKSPACE_DIR" config --local user.name "${AVGRS_GIT_USER_NAME:-AVGRS Agent}"
git -C "$WORKSPACE_DIR" config --local user.email "${AVGRS_GIT_USER_EMAIL:-avgrs@local.dev}"
git -C "$WORKSPACE_DIR" add .
git -C "$WORKSPACE_DIR" commit -m "Initial baseline: interface, SGD MLP candidate, and CPU smoke test"
echo "Initialized inner git repo at $WORKSPACE_DIR/.git"
