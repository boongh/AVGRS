"""Resolve AVGRS worker assignments from Antigravity hook metadata."""

from __future__ import annotations

import os
import re
from contextlib import closing
from pathlib import Path
from typing import Any

from tools._common import utc_now_iso
from tools.db_cli import get_connection, get_experiment_by_session

NON_WORKER_ROLES = {
    "orchestrator",
    "avgrs-orchestrator",
    "researcher",
    "avgrs-researcher",
    "verifier",
    "avgrs-verifier",
    "synthesizer",
    "avgrs-synthesizer",
}
WORKER_MARKER = re.compile(r"\[AVGRS_EXP_ID: (exp_[a-zA-Z0-9_]+)\]")


def is_native_payload(payload: dict[str, Any]) -> bool:
    return any(key in payload for key in ("conversationId", "hookEventName", "toolCall"))


def claim_worker_session(db_path: Path, exp_id: str, session_id: str) -> dict[str, Any] | None:
    """Claim an in-progress experiment without replacing another worker's assignment."""
    with closing(get_connection(db_path=db_path)) as conn, conn:
        conn.execute(
            """
            UPDATE experiments
            SET worker_session_id = ?, updated_at = ?
            WHERE exp_id = ? AND status = 'IN_PROGRESS' AND worker_session_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM experiments WHERE worker_session_id = ?)
            """,
            (session_id, utc_now_iso(), exp_id, session_id),
        )
        row = conn.execute(
            "SELECT * FROM experiments WHERE exp_id = ? AND worker_session_id = ? AND status = 'IN_PROGRESS'",
            (exp_id, session_id),
        ).fetchone()
        return dict(row) if row is not None else None


def resolve_worker(
    payload: dict[str, Any], db_path: Path
) -> dict[str, Any] | None:
    """Return the bound worker experiment or None for a regular conversation."""
    native = is_native_payload(payload)
    prompt = payload.get("lastUserInput")
    first_line = prompt.split("\n", 1)[0].strip() if isinstance(prompt, str) else ""
    marker = WORKER_MARKER.fullmatch(first_line)
    if first_line.startswith("[AVGRS_EXP_ID") and marker is None:
        raise ValueError("Invalid AVGRS worker assignment in lastUserInput")
    assigned = marker[1] if marker else ""

    payload_role = str(
        payload.get("role") or payload.get("agent_name") or payload.get("agent") or ""
    ).strip().lower()
    env_role = os.environ.get("AVGRS_AGENT_ROLE", "").strip().lower()
    role = payload_role or env_role
    if not native and not assigned and payload_role in NON_WORKER_ROLES:
        return None

    session_id = str(
        payload.get("conversationId") or payload.get("session_id")
        or os.environ.get("AVGRS_SESSION_ID") or ""
    ).strip()
    explicit_exp = str(payload.get("exp_id") or os.environ.get("AVGRS_EXP_ID") or "").strip()
    if assigned and explicit_exp and assigned != explicit_exp:
        raise ValueError(f"Worker assignment mismatch: {assigned!r} != {explicit_exp!r}")

    db_exists = db_path.is_file()
    exp = get_experiment_by_session(session_id, db_path=db_path) if session_id and db_exists else None
    non_worker = role in NON_WORKER_ROLES or (native and session_id and not role)
    if exp is None and not assigned and not explicit_exp and non_worker:
        return None
    if not session_id:
        raise ValueError("Missing worker session_id")
    if not db_exists:
        raise ValueError(f"State database not found: {db_path}")
    if exp is None and assigned:
        exp = claim_worker_session(db_path, assigned, session_id)
    if exp is None:
        suffix = f" for experiment {assigned!r}" if assigned else ""
        raise ValueError(f"Unbound session_id {session_id!r}{suffix}")

    expected_exp = assigned or explicit_exp
    if expected_exp and expected_exp != exp["exp_id"]:
        raise ValueError(f"Session exp_id mismatch: {expected_exp!r} != {exp['exp_id']!r}")
    return exp
