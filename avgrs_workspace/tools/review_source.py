"""Read source evidence from the two Git trees pinned for a verifier turn."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_BLOB_BYTES = 2_000_000
COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
READ_REVIEW_SOURCE = {
    "name": "read_review_source",
    "description": (
        "Read numbered lines from a committed src/ file when the supplied review context is missing evidence. "
        "Choose the candidate or seed commit. "
        "Omit path to list committed source files. Use next_line to page through results."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "revision": {"type": "string", "enum": ["candidate", "seed"]},
            "path": {"type": "string", "description": "Repository-relative path under src/"},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1, "description": "Inclusive end line"},
        },
        "required": ["revision"],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class ReviewSource:
    repo: Path
    candidate: str
    seed: str

    def _git(self, *args: str) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(self.repo), "--no-replace-objects", "--literal-pathspecs", *args],
            capture_output=True, timeout=10, check=False,
        )
        if result.returncode:
            raise ValueError("Unable to read the pinned Git source.")
        return result.stdout

    def diff_from(self, previous: str) -> bytes:
        """Show changes between verifier turns, including edits reverted to the seed."""
        if not COMMIT_SHA.fullmatch(previous) or not COMMIT_SHA.fullmatch(self.candidate):
            raise ValueError("Review source requires pinned commits.")
        return self._git("diff", "--no-ext-diff", "--no-textconv", previous, self.candidate, "--", "src/")

    def read(self, revision, path=None, start_line=1, end_line=None):
        if revision not in ("candidate", "seed"):
            raise ValueError("revision must be candidate or seed.")
        commit = self.candidate if revision == "candidate" else self.seed
        if not COMMIT_SHA.fullmatch(commit):
            raise ValueError("Review source requires a pinned commit.")
        if (type(start_line) is not int or start_line < 1
                or end_line is not None and (type(end_line) is not int or end_line < start_line)):
            raise ValueError("Request a positive, inclusive line range.")
        if path is not None:
            if not isinstance(path, str) or len(path) > 1024 or any(
                ord(char) < 32 or char == "\\" for char in path
            ):
                raise ValueError("Provide a repository-relative file path under src/.")
            parsed = PurePosixPath(path)
            if parsed.parts[:1] != ("src",) or ".." in parsed.parts or parsed.as_posix() != path:
                raise ValueError("Provide a repository-relative file path under src/.")

        files = self._files(commit, path or "src/")
        if path is None:
            lines = list(files)
        else:
            oid = files.get(path)
            if oid is None:
                raise ValueError("File not found in the selected commit's src/ tree.")
            blob = self._blob(oid)
            lines = blob.removesuffix(b"\n").decode("utf-8", errors="replace").split("\n") if blob else []

        excerpt = [f"{number}: {line}" for number, line in enumerate(lines[start_line - 1:end_line], start_line)]
        next_line = start_line + len(excerpt)
        return {
            "revision": revision, "commit": commit, "path": path, "total_lines": len(lines),
            "next_line": next_line if next_line <= len(lines) else None, "text": "\n".join(excerpt),
        }

    def _files(self, commit: str, path: str) -> dict[str, str]:
        tree = self._git("ls-tree", "-rz", "--full-tree", commit, "--", path)
        files = {}
        for record in tree.split(b"\0"):
            if not record:
                continue
            metadata, name = record.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            if mode in (b"100644", b"100755") and kind == b"blob":
                files[name.decode("utf-8", errors="replace")] = oid.decode("ascii")

        return files

    def _blob(self, oid: str) -> bytes:
        if int(self._git("cat-file", "-s", oid)) > MAX_BLOB_BYTES:
            raise ValueError("The selected source file exceeds the lookup size limit.")
        blob = self._git("cat-file", "blob", oid)
        if b"\0" in blob:
            raise ValueError("The selected source file is binary.")
        return blob

    def snapshot(self) -> dict[str, str]:
        """Read the candidate's committed text files under src/."""
        if not COMMIT_SHA.fullmatch(self.candidate):
            raise ValueError("Review source requires a pinned commit.")
        return {
            path: self._blob(oid).decode("utf-8", errors="replace")
            for path, oid in self._files(self.candidate, "src/").items()
        }

    def lookup(self, arguments):
        if (not isinstance(arguments, dict) or "revision" not in arguments
                or set(arguments) - READ_REVIEW_SOURCE["inputSchema"]["properties"].keys()):
            return {"error": "Invalid source lookup arguments."}
        try:
            return self.read(**arguments)
        except ValueError as exc:
            return {"error": str(exc)}
        except (OSError, subprocess.TimeoutExpired):
            return {"error": "Unable to read the pinned Git source."}
