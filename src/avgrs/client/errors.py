"""Concrete client SDK exceptions aligned with Stage 5.1 API error envelopes.

All exceptions in this module are pure Python stdlib and map directly to
`avgrs.protocol.errors.ApiErrorCode` wire responses or worker lifecycle
boundaries (Stage 4.2 failure isolation).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

from avgrs.core.types import ArtifactRef, JsonValue
from avgrs.protocol.errors import ApiErrorCode

__all__ = [
    "ApiClientError",
    "ApiErrorCode",
    "ArtifactIntegrityError",
    "AvgrsClientError",
    "CandidateExecutionFailure",
    "LeaseExpiredError",
    "RunnerInfraError",
    "StageInvalidatedError",
]


class AvgrsClientError(Exception):
    """Base exception for all AVGRS client SDK and runner errors."""


class ApiClientError(AvgrsClientError):
    """Structured HTTP error parsed from the canonical Stage 5.1 error envelope.

    Wire format: `{"error": {"code": str, "message": str, "details": dict}}`.
    """

    def __init__(
        self,
        status_code: int,
        code: ApiErrorCode | str,
        message: str,
        details: Mapping[str, JsonValue] | None = None,
        *,
        request_id: str | None = None,
    ) -> None:
        super().__init__(f"[{status_code} {code}] {message}")
        self.status_code: int = status_code
        self.code: ApiErrorCode | str = _coerce_error_code(code)
        self.message: str = message
        self.details: Mapping[str, JsonValue] = MappingProxyType(
            dict(details) if details is not None else {}
        )
        self.request_id: str | None = request_id

    @classmethod
    def from_envelope(
        cls,
        status_code: int,
        envelope: Mapping[str, JsonValue],
        *,
        request_id: str | None = None,
        redact: Callable[[str], str] | None = None,
    ) -> ApiClientError:
        """Parse wire fields before redacting untrusted text."""
        raw_error = envelope.get("error")
        if isinstance(raw_error, Mapping):
            raw_code = raw_error.get("code")
            raw_message = raw_error.get("message")
            raw_details = raw_error.get("details")
            code_str = (
                raw_code if isinstance(raw_code, str) else ApiErrorCode.INTERNAL_ERROR
            )
            message = (
                (redact(raw_message) if redact is not None else raw_message)
                if isinstance(raw_message, str)
                else f"HTTP {status_code} error"
            )
            details: Mapping[str, JsonValue] | None = (
                raw_details if isinstance(raw_details, Mapping) else None
            )
        else:
            code_str = ApiErrorCode.INTERNAL_ERROR
            message = f"HTTP {status_code} error"
            details = None

        coerced = _coerce_error_code(code_str)
        if redact is not None:
            if request_id is not None:
                request_id = redact(request_id)
            if details is not None:
                protocol_keys: tuple[str, ...] = ()
                if coerced == ApiErrorCode.STAGE_INVALIDATED:
                    protocol_keys = ("lease_id", "pinned_tx_id")
                elif coerced == ApiErrorCode.LEASE_EXPIRED:
                    protocol_keys = ("lease_id",)
                details = {
                    (key if key in protocol_keys else redact(key)): _redact_detail(
                        value, redact
                    )
                    for key, value in details.items()
                }
        if coerced == ApiErrorCode.STAGE_INVALIDATED:
            lease_id = _str_detail(details, "lease_id")
            pinned_tx_id = _str_detail(details, "pinned_tx_id")
            return StageInvalidatedError(
                message=message,
                details=details,
                status_code=status_code,
                lease_id=lease_id,
                pinned_tx_id=pinned_tx_id,
                request_id=request_id,
            )
        if coerced == ApiErrorCode.LEASE_EXPIRED:
            lease_id = _str_detail(details, "lease_id")
            return LeaseExpiredError(
                message=message,
                details=details,
                status_code=status_code,
                lease_id=lease_id,
                request_id=request_id,
            )
        if redact is not None and not isinstance(coerced, ApiErrorCode):
            coerced = redact(coerced)
        return cls(
            status_code=status_code,
            code=coerced,
            message=message,
            details=details,
            request_id=request_id,
        )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(status_code={self.status_code!r}, "
            f"code={self.code!r}, message={self.message!r}, "
            f"details={dict(self.details)!r})"
        )


class StageInvalidatedError(ApiClientError):
    """Raised on `409 STAGE_INVALIDATED` when a stage or ancestor rolls back.

    Per Item 15, both local stage rollbacks and transitive ancestor rollbacks
    permanently invalidate active stage-advancing leases (`SEMANTIC_AUDIT`,
    `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on affected nodes (leaving descendant
    `DISPUTE_REVIEW` leases intact). Ancestor `Redo` restores fresh-claim
    eligibility without resurrecting invalidated leases. Signals `LeaseWorker`
    heartbeats to trigger immediate cancellation so in-flight compute or
    verification work aborts cleanly.
    """

    def __init__(
        self,
        message: str = "Pinned stage transaction is no longer active",
        details: Mapping[str, JsonValue] | None = None,
        *,
        status_code: int = 409,
        lease_id: str | None = None,
        pinned_tx_id: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            code=ApiErrorCode.STAGE_INVALIDATED,
            message=message,
            details=details,
            request_id=request_id,
        )
        self.lease_id: str | None = lease_id
        self.pinned_tx_id: str | None = pinned_tx_id


class LeaseExpiredError(ApiClientError):
    """Raised on `409 LEASE_EXPIRED` when a lease deadline has passed."""

    def __init__(
        self,
        message: str = "Lease has expired",
        details: Mapping[str, JsonValue] | None = None,
        *,
        status_code: int = 409,
        lease_id: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            code=ApiErrorCode.LEASE_EXPIRED,
            message=message,
            details=details,
            request_id=request_id,
        )
        self.lease_id: str | None = lease_id


class ArtifactIntegrityError(AvgrsClientError):
    """Raised when locally computed artifact SHA-256 does not match expectation."""

    def __init__(
        self,
        *,
        expected_sha256: str,
        actual_sha256: str,
        message: str | None = None,
    ) -> None:
        msg = message or (
            f"Artifact SHA-256 mismatch: expected {expected_sha256}, "
            f"got {actual_sha256}"
        )
        super().__init__(msg)
        self.expected_sha256: str = expected_sha256
        self.actual_sha256: str = actual_sha256
        self.message: str = msg


class RunnerInfraError(AvgrsClientError):
    """Host or runner infrastructure error that should `RELEASE` the lease.

    Examples: Docker daemon failure, host GPU OOM, disk full, transient I/O
    outage. Preserves Stage Isolation by leaving the node in `VERIFIED` (or its
    current active stage) for another runner to retry after backoff.
    """

    def __init__(
        self,
        reason: str,
        *,
        retry_after_sec: float = 0.0,
        details: Mapping[str, JsonValue] | None = None,
    ) -> None:
        if retry_after_sec < 0:
            raise ValueError("retry_after_sec must be non-negative")
        super().__init__(reason)
        self.reason: str = reason
        self.retry_after_sec: float = retry_after_sec
        self.details: Mapping[str, JsonValue] = MappingProxyType(
            dict(details) if details is not None else {}
        )


class CandidateExecutionFailure(AvgrsClientError):
    """Candidate-caused empirical failure submitted via `SUBMIT` (not `RELEASE`).

    Examples: candidate code syntax/runtime crash, guardrail violation, timeout
    caused by candidate execution, negative experimental assay. Preserves Stage
    Isolation by recording the failure as empirical evidence (`EVIDENCED`) so
    `Acceptance Gate` can adjudicate it to `REJECTED`.
    """

    def __init__(
        self,
        reason_code: str,
        evidence_payload: Mapping[str, JsonValue],
        *,
        output_artifacts: tuple[ArtifactRef, ...] = (),
        receipt: Mapping[str, JsonValue] | None = None,
        message: str | None = None,
    ) -> None:
        super().__init__(message or f"Candidate execution failure: {reason_code}")
        self.reason_code: str = reason_code
        self.evidence_payload: Mapping[str, JsonValue] = MappingProxyType(
            dict(evidence_payload)
        )
        self.output_artifacts: tuple[ArtifactRef, ...] = tuple(output_artifacts)
        self.receipt: Mapping[str, JsonValue] | None = (
            MappingProxyType(dict(receipt)) if receipt is not None else None
        )


def _coerce_error_code(code: ApiErrorCode | str) -> ApiErrorCode | str:
    if isinstance(code, ApiErrorCode):
        return code
    try:
        return ApiErrorCode(code)
    except ValueError:
        return code


def _redact_detail(value: JsonValue, redact: Callable[[str], str]) -> JsonValue:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_detail(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            redact(key): _redact_detail(item, redact) for key, item in value.items()
        }
    return value


def _str_detail(
    details: Mapping[str, JsonValue] | None,
    key: str,
) -> str | None:
    if details is None:
        return None
    val = details.get(key)
    return val if isinstance(val, str) else None
