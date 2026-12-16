"""Replay saved AVGRS verification packets through Gemini Decision 2."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from ._common import load_config
from .lifecycles.contracts import Record
from .review_source import ReviewSource
from .shadow_decisions import RUBRIC_VERSION, _predict, build_review_state

MODEL = "google/gemini-decision-2"
ENDPOINT = "https://openrouter.ai/api/v1/decisions"
REVIEW_ID = ("batch_id", "exp_id", "commit_hash", "iteration")
REVIEW_FIELDS = (
    *REVIEW_ID,
    "recorded_at",
    "harness",
    "review_base_commit",
    "review_file",
    "rubric_version",
    "state_bytes",
    "state_sha256",
    "omitted_source_files",
    "verifier_status",
    "verifier_reason",
)


def replay_candidates(artifacts_dir: Path) -> list[tuple[Path, Record, bool]]:
    """Find distinct historical reviews and identify completed Gemini calls."""
    originals = {}
    completed = set()
    for path in sorted(artifacts_dir.glob("*/shadow_decisions.jsonl")):
        with path.open(encoding="utf-8") as log:
            for line in log:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not all(
                    k in row for k in REVIEW_FIELDS
                ):
                    continue
                if row["exp_id"] != path.parent.name or not row["state_sha256"]:
                    continue
                if row["verifier_status"] not in ("approved", "rejected"):
                    continue
                identity = tuple(row[field] for field in REVIEW_ID)
                if row.get("requested_model") == MODEL and row.get("status") == "ok":
                    completed.add(
                        (identity, row["rubric_version"], row["state_sha256"])
                    )
                if "replayed_at" not in row:
                    originals.setdefault(identity, (path, row))
    return [
        (path, row, (identity, row["rubric_version"], row["state_sha256"]) in completed)
        for identity, (path, row) in sorted(
            originals.items(), key=lambda item: (item[1][1]["recorded_at"], item[0])
        )
    ]


def verified_state(repo: Path, log_path: Path, review: Record) -> str:
    """Rebuild a historical packet and require its original fingerprint."""
    filename = review["review_file"]
    if not filename or Path(filename).name != filename:
        raise ValueError("invalid saved review filename")
    if review["rubric_version"] != RUBRIC_VERSION:
        raise ValueError("the saved rubric version differs from the current version")
    source = ReviewSource(repo, review["commit_hash"], review["review_base_commit"])
    state, _ = build_review_state(
        source, log_path.with_name("HYPOTHESIS.md"), log_path.with_name(filename)
    )
    if (
        not state
        or hashlib.sha256(state.encode()).hexdigest() != review["state_sha256"]
    ):
        raise ValueError("the rebuilt packet does not match the saved fingerprint")
    return state


async def replay(
    client: httpx.AsyncClient, repo: Path, candidates: list[tuple[Path, Record, bool]]
) -> int:
    """Append results individually so an interrupted replay can resume."""
    succeeded = skipped = failed = 0
    for index, (path, review, complete) in enumerate(candidates, 1):
        label = (
            f"[{index}/{len(candidates)}] {review['exp_id']} "
            f"review {review['iteration']}"
        )
        if complete:
            skipped += 1
            continue
        try:
            state = verified_state(repo, path, review)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"{label} · {exc}", file=sys.stderr)
            failed += 1
            continue
        result = await _predict(client, MODEL, state, endpoint=ENDPOINT)
        row = {field: review[field] for field in REVIEW_FIELDS}
        row.update(result, replayed_at=time.time())
        with path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
        status = result["status"]
        http_status = result.get("http_status")
        details = f" ({http_status})" if http_status else ""
        print(f"{label} · {status}{details}", flush=True)
        if status == "ok":
            succeeded += 1
        else:
            failed += 1
            if status == "invalid_response" or http_status in {
                400,
                401,
                402,
                403,
                404,
                422,
                429,
            }:
                print("Stopped after the API error. Rerun to resume.", file=sys.stderr)
                break
    print(f"{succeeded} saved, {skipped} already complete, {failed} failed.")
    return int(failed > 0)


def main() -> int:
    """Replay the requested number of historical reviews."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="Override the workspace root")
    parser.add_argument(
        "--limit",
        type=int,
        default=157,
        help="Number of oldest reviews to replay (default: 157)",
    )
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        parser.error("Set OPENROUTER_API_KEY before replaying")
    paths = load_config(args.workspace)["paths"]

    async def run() -> int:
        candidates = replay_candidates(paths["experiments_artifacts_dir"])
        if len(candidates) < args.limit:
            parser.error(
                f"Found {len(candidates)} historical reviews, expected {args.limit}"
            )
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {key}"}
        ) as client:
            return await replay(
                client, paths["workspace_dir"], candidates[: args.limit]
            )

    with (paths["state_dir"] / "shadow-replay.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("A shadow replay is already running in this workspace")
        return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
