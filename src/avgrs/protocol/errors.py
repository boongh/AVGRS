"""Canonical wire error codes, HTTP statuses, and ErrorEnvelope schema.

Frozen Stage 5.1 REST API error contract shared by the Python M2-I server,
reference client SDK, HTTP black-box conformance suite, and Rust v1.0 port.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from avgrs.core.errors import CoreErrorCode
from avgrs.core.types import JsonValue

type JsonSchema = dict[str, JsonValue]


class ApiErrorCode(StrEnum):
    """Machine-readable error codes asserted by HTTP black-box conformance tests."""

    # Stage 5.1 core stable error codes (19)
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    RATE_LIMITED = "RATE_LIMITED"
    NOT_FOUND = "NOT_FOUND"
    SCHEMA_VALIDATION_FAILED = "SCHEMA_VALIDATION_FAILED"
    INVALID_LINEAGE = "INVALID_LINEAGE"
    PARENT_NOT_ACCEPTED = "PARENT_NOT_ACCEPTED"
    PARENT_TAINTED = "PARENT_TAINTED"
    DIRECTION_NOT_ACTIVE = "DIRECTION_NOT_ACTIVE"
    STAGE_EXPIRED = "STAGE_EXPIRED"
    APPEAL_COOLDOWN_ACTIVE = "APPEAL_COOLDOWN_ACTIVE"
    VOID_LIMIT_REACHED = "VOID_LIMIT_REACHED"
    STAGE_INVALIDATED = "STAGE_INVALIDATED"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    SELF_ATTESTATION_FORBIDDEN = "SELF_ATTESTATION_FORBIDDEN"
    ARTIFACT_HASH_MISMATCH = "ARTIFACT_HASH_MISMATCH"
    ARTIFACT_SIZE_EXCEEDED = "ARTIFACT_SIZE_EXCEEDED"
    ARTIFACT_MEDIA_TYPE_MISMATCH = "ARTIFACT_MEDIA_TYPE_MISMATCH"
    ARTIFACT_METADATA_CONFLICT = "ARTIFACT_METADATA_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"

    # Additional CoreErrorCode & API boundary error codes
    INVALID_TRANSITION = "INVALID_TRANSITION"
    INVALID_POLICY = "INVALID_POLICY"
    INVALID_POINTER = "INVALID_POINTER"
    INVALID_EXTERNAL_REF = "INVALID_EXTERNAL_REF"
    INVALID_EVENT_LOG = "INVALID_EVENT_LOG"
    INVALID_CLAIM_TOKEN = "INVALID_CLAIM_TOKEN"
    IMMUTABLE_FIELD = "IMMUTABLE_FIELD"
    INTERNAL_ERROR = "INTERNAL_ERROR"


STAGE_5_1_CORE_ERROR_CODES: frozenset[ApiErrorCode] = frozenset(
    {
        ApiErrorCode.UNAUTHORIZED,
        ApiErrorCode.FORBIDDEN,
        ApiErrorCode.RATE_LIMITED,
        ApiErrorCode.NOT_FOUND,
        ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ApiErrorCode.INVALID_LINEAGE,
        ApiErrorCode.PARENT_NOT_ACCEPTED,
        ApiErrorCode.PARENT_TAINTED,
        ApiErrorCode.DIRECTION_NOT_ACTIVE,
        ApiErrorCode.STAGE_EXPIRED,
        ApiErrorCode.APPEAL_COOLDOWN_ACTIVE,
        ApiErrorCode.VOID_LIMIT_REACHED,
        ApiErrorCode.STAGE_INVALIDATED,
        ApiErrorCode.LEASE_EXPIRED,
        ApiErrorCode.SELF_ATTESTATION_FORBIDDEN,
        ApiErrorCode.ARTIFACT_HASH_MISMATCH,
        ApiErrorCode.ARTIFACT_SIZE_EXCEEDED,
        ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH,
        ApiErrorCode.IDEMPOTENCY_CONFLICT,
    }
)


ERROR_HTTP_STATUS: Mapping[ApiErrorCode, int] = MappingProxyType(
    {
        ApiErrorCode.UNAUTHORIZED: 401,
        ApiErrorCode.FORBIDDEN: 403,
        ApiErrorCode.RATE_LIMITED: 429,
        ApiErrorCode.NOT_FOUND: 404,
        ApiErrorCode.SCHEMA_VALIDATION_FAILED: 400,
        ApiErrorCode.INVALID_LINEAGE: 400,
        ApiErrorCode.PARENT_NOT_ACCEPTED: 409,
        ApiErrorCode.PARENT_TAINTED: 409,
        ApiErrorCode.DIRECTION_NOT_ACTIVE: 409,
        ApiErrorCode.STAGE_EXPIRED: 409,
        ApiErrorCode.APPEAL_COOLDOWN_ACTIVE: 409,
        ApiErrorCode.VOID_LIMIT_REACHED: 409,
        ApiErrorCode.STAGE_INVALIDATED: 409,
        ApiErrorCode.LEASE_EXPIRED: 409,
        ApiErrorCode.SELF_ATTESTATION_FORBIDDEN: 403,
        ApiErrorCode.ARTIFACT_HASH_MISMATCH: 400,
        ApiErrorCode.ARTIFACT_SIZE_EXCEEDED: 413,
        ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH: 400,
        ApiErrorCode.ARTIFACT_METADATA_CONFLICT: 409,
        ApiErrorCode.IDEMPOTENCY_CONFLICT: 409,
        ApiErrorCode.INVALID_TRANSITION: 409,
        ApiErrorCode.INVALID_POLICY: 400,
        ApiErrorCode.INVALID_POINTER: 400,
        ApiErrorCode.INVALID_EXTERNAL_REF: 400,
        ApiErrorCode.INVALID_EVENT_LOG: 500,
        ApiErrorCode.INVALID_CLAIM_TOKEN: 403,
        ApiErrorCode.IMMUTABLE_FIELD: 400,
        ApiErrorCode.INTERNAL_ERROR: 500,
    }
)


CORE_TO_API_ERROR_CODE: Mapping[CoreErrorCode, ApiErrorCode] = MappingProxyType(
    {
        CoreErrorCode.INVALID_EVENT_LOG: ApiErrorCode.INVALID_EVENT_LOG,
        CoreErrorCode.INVALID_TRANSITION: ApiErrorCode.INVALID_TRANSITION,
        CoreErrorCode.INVALID_POLICY: ApiErrorCode.INVALID_POLICY,
        CoreErrorCode.STAGE_EXPIRED: ApiErrorCode.STAGE_EXPIRED,
        CoreErrorCode.APPEAL_COOLDOWN_ACTIVE: ApiErrorCode.APPEAL_COOLDOWN_ACTIVE,
        CoreErrorCode.VOID_LIMIT_REACHED: ApiErrorCode.VOID_LIMIT_REACHED,
        CoreErrorCode.INVALID_LINEAGE: ApiErrorCode.INVALID_LINEAGE,
        CoreErrorCode.PARENT_NOT_ACCEPTED: ApiErrorCode.PARENT_NOT_ACCEPTED,
        CoreErrorCode.PARENT_TAINTED: ApiErrorCode.PARENT_TAINTED,
        CoreErrorCode.INVALID_POINTER: ApiErrorCode.INVALID_POINTER,
        CoreErrorCode.INVALID_EXTERNAL_REF: ApiErrorCode.INVALID_EXTERNAL_REF,
    }
)


def core_error_to_api_code(code: CoreErrorCode) -> ApiErrorCode:
    """Map a pure core error code to its canonical REST API wire error code."""
    return CORE_TO_API_ERROR_CODE[code]


def http_status_for_error(code: ApiErrorCode) -> int:
    """Return the canonical HTTP status code for an ApiErrorCode."""
    return ERROR_HTTP_STATUS[code]


@dataclass(frozen=True, slots=True)
class ErrorBody:
    """Inner `error` object of the canonical Stage 5.1 error envelope."""

    code: ApiErrorCode
    message: str
    details: Mapping[str, JsonValue]

    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "code": self.code.value,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    """Canonical Stage 5.1 error envelope: `{"error": {code, message, details}}`."""

    error: ErrorBody

    @classmethod
    def create(
        cls,
        code: ApiErrorCode,
        message: str,
        details: Mapping[str, JsonValue] | None = None,
    ) -> ErrorEnvelope:
        """Construct an ErrorEnvelope with an immutable details mapping."""
        frozen_details: Mapping[str, JsonValue] = MappingProxyType(
            dict(details) if details is not None else {}
        )
        return cls(error=ErrorBody(code=code, message=message, details=frozen_details))

    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize to the canonical wire JSON shape."""
        return {"error": self.error.to_dict()}


def make_error_envelope(
    code: ApiErrorCode,
    message: str,
    details: Mapping[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    """Build a JSON-serializable Stage 5.1 error envelope dictionary."""
    return ErrorEnvelope.create(code=code, message=message, details=details).to_dict()


ERROR_BODY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["code", "message", "details"],
    "properties": {
        "code": {
            "type": "string",
            "enum": [code.value for code in ApiErrorCode],
            "description": "Stable machine-readable AVGRS API error code.",
        },
        "message": {
            "type": "string",
            "minLength": 1,
            "description": "Human-readable diagnostic message.",
        },
        "details": {
            "type": "object",
            "additionalProperties": True,
            "description": "Structured machine-readable error metadata.",
        },
    },
}


ERROR_ENVELOPE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["error"],
    "properties": {
        "error": {"$ref": "#/components/schemas/ErrorBody"},
    },
}
