"""Canonical error codes and exception type for the pure AVGRS core."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum


class CoreErrorCode(StrEnum):
    """Machine-readable error codes shared across core, REST API, and Rust v1.0."""

    INVALID_EVENT_LOG = "INVALID_EVENT_LOG"
    INVALID_TRANSITION = "INVALID_TRANSITION"
    INVALID_POLICY = "INVALID_POLICY"
    STAGE_EXPIRED = "STAGE_EXPIRED"
    APPEAL_COOLDOWN_ACTIVE = "APPEAL_COOLDOWN_ACTIVE"
    VOID_LIMIT_REACHED = "VOID_LIMIT_REACHED"
    INVALID_LINEAGE = "INVALID_LINEAGE"
    PARENT_NOT_ACCEPTED = "PARENT_NOT_ACCEPTED"
    PARENT_TAINTED = "PARENT_TAINTED"
    INVALID_POINTER = "INVALID_POINTER"
    INVALID_EXTERNAL_REF = "INVALID_EXTERNAL_REF"


class CoreError(Exception):
    """Deterministic domain error raised by pure AVGRS core functions."""

    def __init__(
        self,
        code: CoreErrorCode,
        message: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, object] = dict(details) if details is not None else {}

    def __repr__(self) -> str:
        return (
            f"CoreError(code={self.code!r}, message={self.message!r}, "
            f"details={self.details!r})"
        )
