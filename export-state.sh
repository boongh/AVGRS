#!/usr/bin/env bash
# Export and import AVGRS runtime state (SQLite DBs, experiments, reports, runs, queue)
# safely as a portable archive without committing runtime state to git.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="${AVGRS_WORKSPACE:-$SCRIPT_DIR/avgrs_workspace}"
CLEANUP_DIR=""

cleanup() {
  if [[ -n "$CLEANUP_DIR" && -d "$CLEANUP_DIR" ]]; then
    rm -rf "$CLEANUP_DIR"
  fi
}
trap cleanup EXIT

usage() {
  cat <<'EOF'
Usage:
  ./export-state.sh export [OPTIONS] [OUTPUT_FILE]
  ./export-state.sh import [OPTIONS] ARCHIVE_FILE
  ./export-state.sh inspect ARCHIVE_FILE

Safely snapshot and restore AVGRS runtime state (avgrs_workspace/state/) using
online SQLite backups (safe even while the daemon is running).

Commands:
  export     Create a compressed archive of avgrs_workspace/state/
  import     Restore an archive into avgrs_workspace/ and verify DB integrity
  inspect    Summarize an archive's contents without extracting

Export options:
  -o, --output PATH        Output archive path
                           (default: ./avgrs-state-YYYY-MM-DD_HHMMSS.tar.zst or .tar.gz)
      --include-html-cache Include state/artifacts/html_cache (skipped by default)
      --include-worktrees  Include worktrees/ alongside state/ (skipped by default)
      --dry-run            Show what would be exported and estimated size, then exit
  -w, --workspace DIR      Override avgrs_workspace path (default: ./avgrs_workspace)

Import options:
      --backup             Move existing state/ to state.bak.<timestamp> before restoring
      --force              Overwrite existing state/ (and bypass active-daemon guard)
  -w, --workspace DIR      Override avgrs_workspace path (default: ./avgrs_workspace)

Examples:
  ./export-state.sh export
  ./export-state.sh export -o ~/avgrs-snapshot.tar.zst --include-html-cache
  ./export-state.sh inspect ~/avgrs-snapshot.tar.zst
  ./export-state.sh import --backup ~/avgrs-snapshot.tar.zst
EOF
}

die() {
  echo "Error: $*" >&2
  exit 1
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"
}

# Pick tar compression flags based on filename extension (or auto-detect zstd/gzip).
tar_compress_flags() {
  local path="$1"
  case "$path" in
    *.tar.zst|*.tzst)
      need_cmd zstd
      echo "--zstd"
      ;;
    *.tar.gz|*.tgz)
      echo "-z"
      ;;
    *.tar.xz|*.txz)
      echo "-J"
      ;;
    *.tar)
      echo ""
      ;;
    *)
      if command -v zstd >/dev/null 2>&1; then
        echo "--zstd"
      else
        echo "-z"
      fi
      ;;
  esac
}

default_archive_name() {
  local stamp
  stamp="$(date +%Y-%m-%d_%H%M%S)"
  if command -v zstd >/dev/null 2>&1; then
    echo "$PWD/avgrs-state-${stamp}.tar.zst"
  else
    echo "$PWD/avgrs-state-${stamp}.tar.gz"
  fi
}

check_daemon_heartbeat() {
  local hb="$1/state/queue/.daemon_heartbeat"
  [[ -f "$hb" ]] || return 1
  python3 - "$hb" <<'PY'
import json, sys, time
try:
    data = json.load(open(sys.argv[1]))
    age = time.time() - float(data.get("epoch", 0))
    pid = data.get("pid", "unknown")
    if age < 120:
        print(f"pid={pid}, heartbeat {int(age)}s ago")
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
}

cmd_export() {
  local output=""
  local include_html_cache=0
  local include_worktrees=0
  local dry_run=0

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      -o|--output)
        [[ $# -ge 2 ]] || die "--output requires a file path"
        output="$2"
        shift 2
        ;;
      --include-html-cache)
        include_html_cache=1
        shift
        ;;
      --include-worktrees)
        include_worktrees=1
        shift
        ;;
      --dry-run)
        dry_run=1
        shift
        ;;
      -w|--workspace)
        [[ $# -ge 2 ]] || die "--workspace requires a directory path"
        WORKSPACE_DIR="$2"
        shift 2
        ;;
      -*)
        die "Unknown export option: $1 (try --help)"
        ;;
      *)
        if [[ -z "$output" ]]; then
          output="$1"
        else
          die "Unexpected argument: $1"
        fi
        shift
        ;;
    esac
  done

  need_cmd python3
  need_cmd tar

  local state_dir="$WORKSPACE_DIR/state"
  [[ -d "$state_dir" ]] || die "State directory not found: $state_dir"

  if [[ -z "$output" ]]; then
    output="$(default_archive_name)"
  fi

  local daemon_info=""
  if daemon_info="$(check_daemon_heartbeat "$WORKSPACE_DIR")"; then
    echo "Note: AVGRS daemon appears active ($daemon_info)."
    echo "      SQLite databases will be snapshotted safely via online backup."
  fi

  local -a tar_excludes=(
    "--exclude=state/state.db"
    "--exclude=state/state.db-wal"
    "--exclude=state/state.db-shm"
    "--exclude=state/token_stats.db"
    "--exclude=state/token_stats.db-wal"
    "--exclude=state/token_stats.db-shm"
    "--exclude=state/queue/.daemon_heartbeat"
  )
  if [[ "$include_html_cache" -eq 0 ]]; then
    tar_excludes+=("--exclude=state/artifacts/html_cache" "--exclude=state/artifacts/html_cache/*")
  fi

  local -a tar_sources=("state")
  if [[ "$include_worktrees" -eq 1 && -d "$WORKSPACE_DIR/worktrees" ]]; then
    tar_sources+=("worktrees")
  fi

  if [[ "$dry_run" -eq 1 ]]; then
    echo "Dry run — would export from: $WORKSPACE_DIR"
    echo "Output archive: $output"
    echo "Include html_cache: $([[ $include_html_cache -eq 1 ]] && echo yes || echo no)"
    echo "Include worktrees:  $([[ $include_worktrees -eq 1 ]] && echo yes || echo no)"
    echo ""
    du -sh "$state_dir"/* 2>/dev/null || true
    if [[ "$include_worktrees" -eq 1 && -d "$WORKSPACE_DIR/worktrees" ]]; then
      du -sh "$WORKSPACE_DIR/worktrees" 2>/dev/null || true
    fi
    return 0
  fi

  local tmp_dir
  tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/avgrs-export.XXXXXX")"
  CLEANUP_DIR="$tmp_dir"
  mkdir -p "$tmp_dir/state"

  local -a backed_up_dbs=()
  for db_name in state.db token_stats.db; do
    if [[ -f "$state_dir/$db_name" ]]; then
      python3 - "$state_dir/$db_name" "$tmp_dir/state/$db_name" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30.0)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
    res = dst.execute("PRAGMA quick_check").fetchone()
    if not res or res[0] != "ok":
        raise RuntimeError(f"Integrity check failed for {src_path}: {res}")
finally:
    dst.close()
    src.close()
PY
      backed_up_dbs+=("state/$db_name")
    fi
  done

  mkdir -p "$(dirname "$output")"
  local raw_tar="$tmp_dir/export.tar"

  tar -cf "$raw_tar" "${tar_excludes[@]}" -C "$WORKSPACE_DIR" "${tar_sources[@]}"
  if [[ "${#backed_up_dbs[@]}" -gt 0 ]]; then
    tar -rf "$raw_tar" -C "$tmp_dir" "${backed_up_dbs[@]}"
  fi

  case "$output" in
    *.tar.zst|*.tzst)
      need_cmd zstd
      zstd -q -f -o "$output" "$raw_tar"
      ;;
    *.tar.gz|*.tgz)
      need_cmd gzip
      gzip -c "$raw_tar" > "$output"
      ;;
    *.tar.xz|*.txz)
      need_cmd xz
      xz -c "$raw_tar" > "$output"
      ;;
    *.tar)
      mv "$raw_tar" "$output"
      ;;
    *)
      if command -v zstd >/dev/null 2>&1; then
        zstd -q -f -o "$output" "$raw_tar"
      else
        need_cmd gzip
        gzip -c "$raw_tar" > "$output"
      fi
      ;;
  esac

  local archive_size
  archive_size="$(du -h "$output" | cut -f1)"
  echo "Exported AVGRS state -> $output ($archive_size)"
  if [[ "${#backed_up_dbs[@]}" -gt 0 ]]; then
    echo "  Verified SQLite backups: ${backed_up_dbs[*]}"
  fi
  if [[ "$include_html_cache" -eq 0 ]]; then
    echo "  Skipped: state/artifacts/html_cache (pass --include-html-cache to include)"
  fi
  echo ""
  echo "To restore on another machine:"
  echo "  ./export-state.sh import --backup $(basename "$output")"
}

cmd_import() {
  local archive=""
  local do_backup=0
  local force=0

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      --backup)
        do_backup=1
        shift
        ;;
      --force)
        force=1
        shift
        ;;
      -w|--workspace)
        [[ $# -ge 2 ]] || die "--workspace requires a directory path"
        WORKSPACE_DIR="$2"
        shift 2
        ;;
      -*)
        die "Unknown import option: $1 (try --help)"
        ;;
      *)
        if [[ -z "$archive" ]]; then
          archive="$1"
        else
          die "Unexpected argument: $1"
        fi
        shift
        ;;
    esac
  done

  [[ -n "$archive" ]] || die "import requires an ARCHIVE_FILE (try --help)"
  [[ -f "$archive" ]] || die "Archive not found: $archive"

  need_cmd python3
  need_cmd tar

  local comp_flag
  comp_flag="$(tar_compress_flags "$archive")"
  local -a list_cmd=(tar)
  [[ -n "$comp_flag" ]] && list_cmd+=("$comp_flag")
  list_cmd+=(-tf "$archive")

  local listing
  listing="$("${list_cmd[@]}")"
  if ! grep -q '^state/' <<< "$listing"; then
    die "Archive does not appear to be an AVGRS state export (missing state/ entries): $archive"
  fi

  local daemon_info=""
  if daemon_info="$(check_daemon_heartbeat "$WORKSPACE_DIR")"; then
    if [[ "$force" -ne 1 ]]; then
      die "AVGRS daemon appears active ($daemon_info). Stop it first, or re-run with --force."
    fi
    echo "Warning: Proceeding despite active daemon ($daemon_info) because --force was set." >&2
  fi

  mkdir -p "$WORKSPACE_DIR"
  local state_dir="$WORKSPACE_DIR/state"

  if [[ -f "$state_dir/state.db" || -f "$state_dir/token_stats.db" ]]; then
    if [[ "$do_backup" -eq 1 ]]; then
      local backup_dir="$WORKSPACE_DIR/state.bak.$(date +%Y-%m-%d_%H%M%S)"
      mv "$state_dir" "$backup_dir"
      echo "Backed up existing state -> $backup_dir"
    elif [[ "$force" -eq 1 ]]; then
      rm -f "$state_dir"/state.db* "$state_dir"/token_stats.db* "$state_dir/queue/.daemon_heartbeat"
    else
      die "Target already contains state DBs in $state_dir. Re-run with --backup or --force."
    fi
  fi

  local -a extract_cmd=(tar)
  [[ -n "$comp_flag" ]] && extract_cmd+=("$comp_flag")
  extract_cmd+=(-xf "$archive" -C "$WORKSPACE_DIR")
  "${extract_cmd[@]}"

  # Ensure no stale WAL/SHM/heartbeat files remain.
  rm -f "$state_dir"/state.db-wal "$state_dir"/state.db-shm \
        "$state_dir"/token_stats.db-wal "$state_dir"/token_stats.db-shm \
        "$state_dir/queue/.daemon_heartbeat"

  # Verify SQLite databases after restore.
  for db_name in state.db token_stats.db; do
    if [[ -f "$state_dir/$db_name" ]]; then
      python3 - "$state_dir/$db_name" <<'PY'
import sqlite3, sys
db_path = sys.argv[1]
conn = sqlite3.connect(db_path)
try:
    res = conn.execute("PRAGMA quick_check").fetchone()
    if not res or res[0] != "ok":
        raise RuntimeError(f"Integrity check failed for {db_path}: {res}")
finally:
    conn.close()
PY
    fi
  done

  local exp_count=0 run_count=0 rep_count=0
  [[ -d "$state_dir/artifacts/experiments" ]] && exp_count="$(find "$state_dir/artifacts/experiments" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')"
  [[ -d "$state_dir/runs" ]] && run_count="$(find "$state_dir/runs" -maxdepth 1 -type f | wc -l | tr -d ' ')"
  [[ -d "$state_dir/reports" ]] && rep_count="$(find "$state_dir/reports" -maxdepth 1 -type f | wc -l | tr -d ' ')"

  echo "Imported AVGRS state into: $state_dir"
  echo "  SQLite quick_check: OK"
  echo "  Experiments: $exp_count | Runs: $run_count | Reports: $rep_count"
}

cmd_inspect() {
  local archive=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      -*)
        die "Unknown inspect option: $1"
        ;;
      *)
        archive="$1"
        shift
        ;;
    esac
  done

  [[ -n "$archive" ]] || die "inspect requires an ARCHIVE_FILE"
  [[ -f "$archive" ]] || die "Archive not found: $archive"
  need_cmd tar

  local comp_flag
  comp_flag="$(tar_compress_flags "$archive")"
  local -a list_cmd=(tar)
  [[ -n "$comp_flag" ]] && list_cmd+=("$comp_flag")
  list_cmd+=(-tf "$archive")

  local listing
  listing="$("${list_cmd[@]}")"

  local size file_count has_state_db has_token_db has_html_cache has_worktrees
  size="$(du -h "$archive" | cut -f1)"
  file_count="$(grep -cv '/$' <<< "$listing" || true)"
  has_state_db="$(grep -qx 'state/state.db' <<< "$listing" && echo yes || echo no)"
  has_token_db="$(grep -qx 'state/token_stats.db' <<< "$listing" && echo yes || echo no)"
  has_html_cache="$(grep -q '^state/artifacts/html_cache/' <<< "$listing" && echo yes || echo no)"
  has_worktrees="$(grep -q '^worktrees/' <<< "$listing" && echo yes || echo no)"

  echo "Archive: $archive ($size)"
  echo "  Files:          $file_count"
  echo "  state.db:       $has_state_db"
  echo "  token_stats.db: $has_token_db"
  echo "  html_cache:     $has_html_cache"
  echo "  worktrees:      $has_worktrees"
}

if [[ $# -eq 0 ]]; then
  usage
  exit 0
fi

case "$1" in
  -h|--help)
    usage
    exit 0
    ;;
  export)
    shift
    cmd_export "$@"
    ;;
  import)
    shift
    cmd_import "$@"
    ;;
  inspect)
    shift
    cmd_inspect "$@"
    ;;
  *)
    die "Unknown command: $1 (expected: export, import, inspect; try --help)"
    ;;
esac
