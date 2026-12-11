"""Git worktree manager CLI for isolated AVGRS candidate implementations."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import load_config, resolve_path, resolve_workspace_root, utc_now_iso  # noqa: E402
from tools.db_cli import bind_session, get_connection, get_experiment, set_status  # noqa: E402

EXP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _validate_exp_id(exp_id: str) -> str:
    if not EXP_ID_RE.match(exp_id):
        raise ValueError(f"Invalid exp_id {exp_id!r}")
    return exp_id


def _run_git(repo_dir: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        check=check,
        text=True,
        capture_output=True,
    )


def _source_diff(worktree: Path, *revisions: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(worktree), "--no-replace-objects", "diff", "--no-ext-diff",
         "--no-textconv", *revisions, "--", "src/"],
        capture_output=True, check=True,
    ).stdout


def create_worktree(
    exp_id: str,
    hypothesis_file: str | Path | None = None,
    hypothesis_text: str | None = None,
    base_ref: str = "HEAD",
    session_id: str | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Create sibling worktree worktrees/<exp_id> on branch exp/<exp_id>."""
    _validate_exp_id(exp_id)
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    workspace_dir = resolve_path(cfg, "workspace_dir")
    worktrees_dir = resolve_path(cfg, "worktrees_dir")
    exp_artifacts_dir = resolve_path(cfg, "experiments_artifacts_dir") / exp_id
    db_path = resolve_path(cfg, "db_path")

    explicit_hypothesis_supplied = hypothesis_file is not None or hypothesis_text is not None

    exp_record: dict[str, Any] | None = None
    if db_path.is_file():
        try:
            exp_record = get_experiment(exp_id, db_path=db_path)["experiment"]
        except KeyError:
            exp_record = None

    resolved_text: str | None = None
    if hypothesis_file is not None:
        src_file = Path(hypothesis_file)
        if not src_file.is_file():
            raise FileNotFoundError(f"Hypothesis file not found: {src_file}")
        resolved_text = src_file.read_text(encoding="utf-8")
    elif hypothesis_text is not None:
        resolved_text = hypothesis_text
    else:
        candidate_files: list[Path] = []
        if exp_record is not None:
            raw_hyp_path = exp_record.get("hypothesis_path")
            if isinstance(raw_hyp_path, str) and raw_hyp_path.strip():
                hp = Path(raw_hyp_path.strip())
                if hp.is_absolute():
                    candidate_files.append(hp)
                else:
                    candidate_files.append(ws_root / hp)
                    candidate_files.append(hp)
        candidate_files.append(exp_artifacts_dir / "HYPOTHESIS.md")
        candidate_files.append(exp_artifacts_dir / "hypothesis.md")

        for cand in candidate_files:
            if cand.is_file():
                resolved_text = cand.read_text(encoding="utf-8")
                break

        if resolved_text is None and exp_record is not None:
            resolved_text = f"# {exp_record['title']}\n\n{exp_record['hypothesis']}\n"

    if resolved_text is None:
        resolved_text = f"# Experiment {exp_id}\n"

    worktrees_dir.mkdir(parents=True, exist_ok=True)
    wt_path = worktrees_dir / exp_id
    branch = f"exp/{exp_id}"

    base_commit = _run_git(
        workspace_dir,
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
    ).stdout.strip()
    # The host and dev container share this repo under different absolute paths.
    _run_git(workspace_dir, ["worktree", "add", "--lock", "-b", branch, str(wt_path), base_commit])

    base_smoke = workspace_dir / "tests" / "smoke_test.py"
    if base_smoke.is_file():
        wt_smoke = wt_path / "tests" / "smoke_test.py"
        wt_smoke.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(base_smoke, wt_smoke)

    wt_hyp_path = wt_path / "HYPOTHESIS.md"
    wt_hyp_path.write_text(resolved_text, encoding="utf-8")

    exp_artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifact_hyp_path = exp_artifacts_dir / "HYPOTHESIS.md"
    if explicit_hypothesis_supplied or not artifact_hyp_path.exists():
        artifact_hyp_path.write_text(resolved_text, encoding="utf-8")

    if db_path.is_file() and exp_record is not None:
        if session_id:
            bind_session(exp_id=exp_id, session_id=session_id, db_path=db_path)
        hypothesis_path = artifact_hyp_path.resolve()
        if hypothesis_path.is_relative_to(ws_root):
            hypothesis_path = hypothesis_path.relative_to(ws_root)
        set_status(
            exp_id=exp_id,
            status="IN_PROGRESS",
            hypothesis_path=exp_record["hypothesis_path"] or hypothesis_path.as_posix(),
            db_path=db_path,
        )

    return {
        "exp_id": exp_id,
        "worktree_path": str(wt_path.resolve()),
        "branch": branch,
        "base_commit": base_commit,
        "hypothesis_path": str(wt_hyp_path.resolve()),
    }


def export_diff(
    exp_id: str,
    out_path: str | Path | None = None,
    base_ref: str = "HEAD",
    commit: bool = False,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Export candidate diff under src/ (including new files) without touching HYPOTHESIS.md."""
    _validate_exp_id(exp_id)
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    workspace_dir = resolve_path(cfg, "workspace_dir")
    wt_path = resolve_path(cfg, "worktrees_dir") / exp_id
    db_path = resolve_path(cfg, "db_path")

    if not wt_path.is_dir():
        raise FileNotFoundError(f"Worktree not found: {wt_path}")
    editable = ("PROPOSED", "IN_PROGRESS", "IMPL_READY")
    if db_path.is_file():
        with closing(get_connection(db_path=db_path)) as conn:
            row = conn.execute("SELECT status FROM experiments WHERE exp_id=?", (exp_id,)).fetchone()
        if row and row["status"] not in editable:
            raise ValueError(f"Experiment {exp_id} is {row['status']}; its exported revision is frozen")

    base_commit = _run_git(
        workspace_dir,
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
    ).stdout.strip()
    mb_proc = _run_git(wt_path, ["merge-base", "HEAD", base_commit], check=False)
    diff_base = (
        mb_proc.stdout.strip()
        if mb_proc.returncode == 0 and mb_proc.stdout.strip()
        else base_commit
    )

    _run_git(wt_path, ["add", "-N", "--", "src/"])

    if commit:
        status_out = _run_git(wt_path, ["status", "--porcelain", "--", "src/"]).stdout.strip()
        if status_out:
            _run_git(wt_path, ["add", "--", "src/"])
            _run_git(
                wt_path,
                [
                    "-c",
                    "user.name=AVGRS",
                    "-c",
                    "user.email=avgrs@local",
                    "commit",
                    "-m",
                    f"Experiment {exp_id} candidate implementation",
                ],
            )

    commit_hash = _run_git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
    revisions = [diff_base, commit_hash] if commit else [diff_base]
    diff_bytes = _source_diff(wt_path, *revisions)

    target_out = (
        Path(out_path)
        if out_path is not None
        else resolve_path(cfg, "experiments_artifacts_dir") / exp_id / "candidate.diff"
    )
    target_out.parent.mkdir(parents=True, exist_ok=True)
    parent_review = None
    review_base = diff_base
    review_bytes = diff_bytes
    with ExitStack() as stack:
        if db_path.is_file():
            conn = stack.enter_context(closing(get_connection(db_path=db_path)))
            stack.enter_context(conn)
            # Serialize publication with queue submission, preserving the lifecycle state.
            updated = conn.execute(
                """UPDATE experiments SET diff_path=?, commit_hash=?, updated_at=?
                   WHERE exp_id=? AND status IN (?, ?, ?)""",
                (str(target_out.resolve()), commit_hash, utc_now_iso(), exp_id, *editable),
            )
            if not updated.rowcount and conn.execute(
                "SELECT 1 FROM experiments WHERE exp_id=?", (exp_id,)
            ).fetchone():
                raise ValueError(f"Experiment {exp_id} advanced during export; its exported revision is frozen")
            if commit:
                parent = conn.execute(
                    """SELECT e.src_exp_id, x.commit_hash
                       FROM edges e JOIN experiments x ON x.exp_id = e.src_exp_id
                       WHERE e.dst_exp_id = ? ORDER BY e.id LIMIT 1""",
                    (exp_id,),
                ).fetchone()
                if parent:
                    parent_id, recorded_commit = parent
                    parent_sha = None
                    if recorded_commit:
                        resolved = _run_git(
                            wt_path, ["--no-replace-objects", "rev-parse", "--verify",
                                      "--end-of-options", f"{recorded_commit}^{{commit}}"],
                            check=False,
                        )
                        if resolved.returncode == 0:
                            parent_sha = resolved.stdout.strip()
                    parent_review = {
                        "exp_id": parent_id,
                        "commit_hash": parent_sha,
                        "diff_path": None,
                    }
        staging = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=target_out.parent)))
        temp_diff = staging / "export.diff"
        review_path = None
        if commit:
            # Keep the exact review input even if another export refreshes candidate.diff.
            review_prefix = "candidate"
            if parent_review and parent_review["commit_hash"]:
                review_base = parent_review["commit_hash"]
                review_bytes = _source_diff(wt_path, review_base, commit_hash)
                review_prefix = "parent"
            review_path = target_out.with_name(
                f"{review_prefix}-{hashlib.sha256(review_bytes).hexdigest()}.diff"
            )
            temp_diff.write_bytes(review_bytes)
            temp_diff.replace(review_path)
            if review_prefix == "parent":
                parent_review["diff_path"] = str(review_path.resolve())
        temp_diff.write_bytes(diff_bytes)
        temp_diff.replace(target_out)

    return {
        "exp_id": exp_id,
        "diff_path": str(target_out.resolve()),
        "review_diff_path": str(review_path.resolve()) if review_path else None,
        "review_base_commit": review_base if commit else None,
        "review_has_changes": bool(review_bytes.strip()),
        "parent_review": parent_review,
        "commit_hash": commit_hash,
        "bytes": len(diff_bytes),
        "has_changes": bool(diff_bytes.strip()),
    }


def cleanup_worktree(
    exp_id: str,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Force-remove sibling worktree and delete its exp/<exp_id> branch."""
    _validate_exp_id(exp_id)
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    workspace_dir = resolve_path(cfg, "workspace_dir")
    wt_path = resolve_path(cfg, "worktrees_dir") / exp_id
    branch = f"exp/{exp_id}"

    had_checkout = wt_path.exists() or wt_path.is_symlink()
    if wt_path.is_symlink():
        wt_path.unlink(missing_ok=True)

    remove = ["worktree", "remove", "--force", "--force"]
    proc = _run_git(workspace_dir, [*remove, str(wt_path)], check=False)
    if proc.returncode:
        # A checkout may be registered under another mount. Remove only the
        # matching registration to keep other experiments' worktrees intact.
        for entry in list_worktrees(ws_root):
            registered_path = Path(entry["worktree"])
            if registered_path == wt_path:
                proc.check_returncode()
            if registered_path.name != exp_id or entry.get("branch") != f"refs/heads/{branch}":
                continue
            if (registered_path.exists() or registered_path.is_symlink()) and registered_path.resolve() != wt_path:
                raise ValueError(f"Experiment {exp_id} is registered at {registered_path}, expected {wt_path}")
            _run_git(workspace_dir, [*remove, str(registered_path)])
            break
        if wt_path.is_dir():
            shutil.rmtree(wt_path)

    removed_branch = False
    branch_check = _run_git(workspace_dir, ["rev-parse", "--verify", f"refs/heads/{branch}"], check=False)
    if branch_check.returncode == 0:
        del_proc = _run_git(workspace_dir, ["branch", "-D", branch], check=False)
        removed_branch = del_proc.returncode == 0

    return {
        "exp_id": exp_id,
        "removed_worktree": had_checkout and not (wt_path.exists() or wt_path.is_symlink()),
        "removed_branch": removed_branch,
    }


def list_worktrees(workspace_root: str | Path | None = None) -> list[dict[str, str]]:
    """Parse git worktree list --porcelain into structured JSON entries."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    workspace_dir = resolve_path(cfg, "workspace_dir")
    raw = _run_git(workspace_dir, ["worktree", "list", "--porcelain"]).stdout

    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in raw.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        if " " in line:
            k, v = line.split(" ", 1)
            current[k] = v
        else:
            current[line] = "true"
    if current:
        entries.append(current)
    return entries


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AVGRS Git Worktree Manager CLI")
    parser.add_argument("--workspace", help="Override avgrs_workspace root path")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create sibling worktree for an experiment")
    p_create.add_argument("--exp-id", required=True)
    p_create.add_argument("--hypothesis-file")
    p_create.add_argument("--hypothesis-text")
    p_create.add_argument("--base-ref", default="HEAD")
    p_create.add_argument("--session-id")

    for name in ("export-diff", "diff"):
        p_diff = sub.add_parser(name, help="Export candidate.diff under src/")
        p_diff.add_argument("--exp-id", required=True)
        p_diff.add_argument("--out")
        p_diff.add_argument("--base-ref", default="HEAD")
        p_diff.add_argument("--commit", action="store_true")

    p_clean = sub.add_parser("cleanup", help="Remove sibling worktree and branch")
    p_clean.add_argument("--exp-id", required=True)

    sub.add_parser("list", help="List active git worktrees")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result: Any = create_worktree(
                exp_id=args.exp_id,
                hypothesis_file=args.hypothesis_file,
                hypothesis_text=args.hypothesis_text,
                base_ref=args.base_ref,
                session_id=args.session_id,
                workspace_root=args.workspace,
            )
        elif args.command in ("export-diff", "diff"):
            result = export_diff(
                exp_id=args.exp_id,
                out_path=args.out,
                base_ref=args.base_ref,
                commit=args.commit,
                workspace_root=args.workspace,
            )
        elif args.command == "cleanup":
            result = cleanup_worktree(exp_id=args.exp_id, workspace_root=args.workspace)
        elif args.command == "list":
            result = list_worktrees(workspace_root=args.workspace)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except (ValueError, FileNotFoundError, subprocess.CalledProcessError) as exc:
        err_msg = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        print(json.dumps({"ok": False, "error": err_msg}), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
