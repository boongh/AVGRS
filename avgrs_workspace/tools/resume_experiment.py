"""Restore one interrupted experiment while the calling batch holds its branch lock."""

import argparse
import json
import re
import shutil
import tempfile
from contextlib import closing
from pathlib import Path

if __package__:
    from ._common import load_config, resolve_path, utc_now_iso
    from .db_cli import get_connection
    from .worktree_cli import _run_git, _validate_exp_id
else:
    from _common import load_config, resolve_path, utc_now_iso
    from db_cli import get_connection
    from worktree_cli import _run_git, _validate_exp_id


def _attach(repo, tree, branch, revision):
    """Rebuild missing worktree metadata without checking out over local edits."""
    if tree.is_symlink():
        raise ValueError("Cannot resume a linked worktree")
    pointer = tree / ".git"
    admin = repo / ".git" / "worktrees" / tree.name
    if pointer.is_symlink() or pointer.is_dir() or admin.is_symlink():
        raise ValueError("Unexpected worktree metadata")
    other = None
    if pointer.exists():
        link = pointer.read_text().strip()
        if not link.startswith("gitdir: ") or Path(link[8:]).name != tree.name:
            raise ValueError("Unrecognized worktree pointer")
        other = (tree / link[8:]).resolve()
        if other.exists() and other != admin.resolve():
            raise ValueError("Worktree belongs to another checkout")

    ref = f"refs/heads/{branch}"
    head = _run_git(repo, ["rev-parse", "--verify", ref], check=False).stdout.strip()
    if revision and head and head != revision:
        raise ValueError("Branch tip differs from recorded revision")
    create = [] if head else ["-b", branch]
    start = branch if head else revision or "HEAD"
    if not tree.exists() and not admin.exists():
        _run_git(repo, ["worktree", "add", "--lock", *create, str(tree), start])
    elif not admin.exists():
        if not (tree / "src").is_dir():
            raise ValueError("Existing checkout is missing src")
        # Give the temporary checkout the final basename so Git assigns the
        # correct administrative directory. Only its pointer moves into place.
        with tempfile.TemporaryDirectory(dir=tree.parent) as tmp:
            empty = Path(tmp) / tree.name
            _run_git(
                repo,
                [
                    "worktree",
                    "add",
                    "--lock",
                    "--no-checkout",
                    *create,
                    str(empty),
                    start,
                ],
            )
            _run_git(empty, ["read-tree", "HEAD"])
            (empty / ".git").replace(pointer)
            _run_git(repo, ["worktree", "repair", str(tree)])
    else:
        if not tree.is_dir() or not (tree / "src").is_dir():
            raise ValueError("Registered checkout is missing source files")
        if (admin / "HEAD").read_text().strip() != f"ref: {ref}":
            raise ValueError("Registered checkout has a different branch")
        former = Path((admin / "gitdir").read_text().strip())
        if former.exists() and former.resolve() != pointer.resolve():
            raise ValueError("Branch is checked out elsewhere")
        # The host and agent container may use different absolute mount paths.
        if other != admin.resolve():
            pointer.write_text(f"gitdir: {admin}\n")
            _run_git(repo, ["worktree", "repair", str(tree)])
    if _run_git(tree, ["symbolic-ref", "HEAD"]).stdout.strip() != ref:
        raise ValueError("Unexpected worktree branch")
    return _run_git(tree, ["rev-parse", "HEAD"]).stdout.strip()


def resume(exp_id, workspace_root=None):
    cfg = load_config(workspace_root)
    repo = resolve_path(cfg, "workspace_dir")
    tree = resolve_path(cfg, "worktrees_dir") / _validate_exp_id(exp_id)
    directory = resolve_path(cfg, "experiments_artifacts_dir") / exp_id
    pending = resolve_path(cfg, "queue_pending_dir")
    with closing(get_connection(db_path=resolve_path(cfg, "db_path"))) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM experiments WHERE exp_id=?", (exp_id,)
        ).fetchone()
        if not row or row["status"] not in {"PROPOSED", "IN_PROGRESS", "IMPL_READY"}:
            return None
        if any(
            (queue / f"{exp_id}.json").exists()
            for queue in (pending, pending.parent / "recovery")
        ):
            return None
        if conn.execute(
            "SELECT 1 FROM synthesis_jobs WHERE exp_id=? AND completed_at IS NULL",
            (exp_id,),
        ).fetchone():
            return None

        parent = conn.execute(
            """SELECT x.commit_hash FROM edges e JOIN experiments x ON x.exp_id=e.src_exp_id
               WHERE e.dst_exp_id=? ORDER BY e.id LIMIT 1""",
            (exp_id,),
        ).fetchone()
        revision = row["commit_hash"]
        if not revision and parent and not tree.exists():
            revision = parent["commit_hash"]
        if revision and not re.fullmatch("[0-9a-f]{40,64}", revision):
            raise ValueError("Invalid revision")
        tree.parent.mkdir(parents=True, exist_ok=True)
        restored = not tree.exists()
        head = _attach(repo, tree, f"exp/{exp_id}", revision)
        directory.mkdir(parents=True, exist_ok=True)
        hypothesis = directory / "HYPOTHESIS.md"
        local = tree / hypothesis.name
        if not hypothesis.exists():
            hypothesis.write_text(
                local.read_text()
                if local.exists()
                else f"# {row['title']}\n\n{row['hypothesis']}\n"
            )
        if not local.exists():
            shutil.copyfile(hypothesis, local)
        if restored and (repo / "tests/smoke_test.py").is_file():
            (tree / "tests").mkdir(exist_ok=True)
            shutil.copyfile(repo / "tests/smoke_test.py", tree / "tests/smoke_test.py")

        verdict = directory / "verification.json"
        review = json.loads(verdict.read_bytes()) if verdict.is_file() else {}
        if review and review.get("exp_id") != exp_id:
            raise ValueError("Review identity mismatch")
        result = {"status": row["status"], "iteration": 1}
        if review:
            same = review["commit_hash"] == head == row["commit_hash"]
            dirty = _run_git(
                tree, ["status", "--porcelain", "--", "src/"]
            ).stdout.strip()
            if (
                same
                and review.get("approved") is True
                and not dirty
                and row["status"] == "IMPL_READY"
            ):
                result["approved_commit"] = head
            elif review.get("approved") is False:
                result["iteration"] = int(review.get("iteration", 1)) + 1
                result["prior_feedback"] = review["reason"]
                if same and (row["status"] == "IN_PROGRESS" or not dirty):
                    result["status"] = "IN_PROGRESS"
                    result["revision"] = {
                        "reason": review["reason"],
                        "review_file": review["review_file"],
                    }
        if result["status"] == "PROPOSED":
            result["status"] = "IN_PROGRESS"
        conn.execute(
            """UPDATE experiments SET worker_session_id=NULL, status=?, updated_at=?
                        WHERE exp_id=?""",
            (result["status"], utc_now_iso(), exp_id),
        )
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exp-id", required=True)
    print(json.dumps(resume(parser.parse_args().exp_id)))
