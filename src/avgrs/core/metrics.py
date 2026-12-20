"""RFC 6901 JSON Pointer parsing and domain-blind indexed metric extraction."""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Sequence

from .errors import CoreError, CoreErrorCode
from .types import IndexedMetricSpec, JsonValue

_MAX_INDEX_DIGITS = len(str(sys.maxsize))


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
    if pointer == "":
        return ()
    if not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
        raise CoreError(CoreErrorCode.INVALID_POINTER, "Malformed JSON Pointer")
    return tuple(
        token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/")
    )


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
    return _resolve(doc, parse_json_pointer(pointer))


def _resolve(value: JsonValue, tokens: tuple[str, ...]) -> tuple[bool, JsonValue]:
    for token in tokens:
        if isinstance(value, dict):
            if token not in value:
                return False, None
            value = value[token]
        elif isinstance(value, list):
            # Bound the digit count before int() even for arbitrarily long tokens.
            if len(token) > _MAX_INDEX_DIGITS or not re.fullmatch(
                r"0|[1-9][0-9]*", token
            ):
                return False, None
            index = int(token)
            if index >= len(value):
                return False, None
            value = value[index]
        else:
            return False, None
    return True, value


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
    paths: dict[str, tuple[str, ...]] = {}
    for spec in specs:
        if not spec.name.strip() or spec.name in paths:
            raise CoreError(
                CoreErrorCode.INVALID_POINTER,
                "Metric names must be nonblank and unique",
            )
        paths[spec.name] = parse_json_pointer(spec.pointer)

    metrics: dict[str, float] = {}
    for name, tokens in paths.items():
        _, value = _resolve(evidence_payload, tokens)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CoreError(
                CoreErrorCode.INVALID_POINTER, f"Non-numeric metric {name!r}"
            )
        try:
            number = float(value)
        except OverflowError as exc:
            raise CoreError(
                CoreErrorCode.INVALID_POINTER, f"Metric {name!r} exceeds float range"
            ) from exc
        if not math.isfinite(number):
            raise CoreError(
                CoreErrorCode.INVALID_POINTER, f"Non-finite metric {name!r}"
            )
        metrics[name] = number
    return metrics
