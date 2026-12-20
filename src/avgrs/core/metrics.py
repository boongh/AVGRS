"""RFC 6901 JSON Pointer parsing and domain-blind indexed metric extraction.

M1-I implementation target. Pure functions only.
"""

from __future__ import annotations

from collections.abc import Sequence

from .types import IndexedMetricSpec, JsonValue


def parse_json_pointer(pointer: str) -> tuple[str, ...]:
    """Parse an RFC 6901 JSON Pointer into unescaped reference tokens.

    Rules:
    - `""` (empty string) refers to the whole document and returns `()`.
    - Any non-empty pointer must start with `"/"`; otherwise raise
      `CoreError(INVALID_POINTER)`.
    - Escape sequences inside tokens: `~1` -> `/` and `~0` -> `~` (unescaped in
      that order so `~01` becomes `~1`, NOT `/`).
    - Any invalid tilde escape (trailing `~` or `~` followed by anything other
      than `0` or `1`) raises `CoreError(INVALID_POINTER)`.
    """
    raise NotImplementedError("M1-I: implement parse_json_pointer")


def resolve_json_pointer(doc: JsonValue, pointer: str) -> tuple[bool, JsonValue]:
    """Resolve an RFC 6901 JSON Pointer against `doc`.

    - Validates `pointer` via `parse_json_pointer` (raises `CoreError(INVALID_POINTER)`
      if malformed).
    - Returns `(True, value)` if the target path exists in `doc`.
    - Returns `(False, None)` if any intermediate key/index is missing or traverses
      into a scalar.
    - For list traversal, array indices must follow RFC 6901 (`"0"` or `[1-9][0-9]*`;
      leading zeros like `"01"`, negative numbers, and `"-"` do not match any element
      and return `(False, None)`).
    """
    raise NotImplementedError("M1-I: implement resolve_json_pointer")


def extract_indexed_metrics(
    evidence_payload: JsonValue,
    specs: Sequence[IndexedMetricSpec],
) -> dict[str, float]:
    """Extract numeric indexed metrics declared by a Direction from an evidence payload.

    Rules:
    - Validate all `specs` first:
      - `spec.name` must be non-empty after stripping whitespace and unique across
        `specs` (else raise `CoreError(INVALID_POINTER)`).
      - `spec.pointer` must be a valid RFC 6901 pointer
        (else raise `CoreError(INVALID_POINTER)`).
    - For each spec:
      - Resolve `spec.pointer` in `evidence_payload`.
      - If missing (`found is False`) or resolved value is `None`: omit from result
        dict (supports optional metrics, e.g., higher tiers not reached).
      - If resolved value is `bool` (`isinstance(True, int)` is True in Python):
        raise `CoreError(INVALID_POINTER)` — booleans are not numeric metrics.
      - If resolved value is `int` or `float`: must be finite (`math.isfinite`), else
        raise `CoreError(INVALID_POINTER)`; store as `float(value)`.
      - Any other non-null type (`str`, `list`, `dict`) raises
        `CoreError(INVALID_POINTER)`.
    """
    raise NotImplementedError("M1-I: implement extract_indexed_metrics")
