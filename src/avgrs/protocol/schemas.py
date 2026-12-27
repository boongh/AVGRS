"""Frozen `/api/v1/*` wire schemas, protocol enums, and OpenAPI 3.1 builder.

Defines the exact Stage 5.1/5.2 HTTP wire contract as pure-stdlib JSON Schema
2020-12 dictionaries plus a deterministic OpenAPI 3.1.0 builder matching
`openapi.json`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from avgrs.core.types import (
    EventKind,
    GateType,
    InformationalRelation,
    JsonValue,
    LineageKind,
    MetricOrder,
    NodeStage,
)
from avgrs.protocol.errors import (
    ERROR_BODY_SCHEMA,
    ERROR_ENVELOPE_SCHEMA,
    ApiErrorCode,
    JsonSchema,
    http_status_for_error,
)

PROTOCOL_VERSION: str = "0.2.5"
SCHEMA_VERSION: str = "0.2.5"
API_PREFIX: str = "/api/v1"
MAX_ARTIFACT_BYTES: int = 100 * 1024 * 1024  # 100 MiB (104,857,600 bytes)
DEFAULT_PAGE_LIMIT: int = 50
MAX_PAGE_LIMIT: int = 200
SHA256_PATTERN: str = r"^[0-9a-f]{64}$"
DIRECTION_ID_PATTERN: str = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$"

# Canonical HTTP header names
HEADER_AUTHORIZATION: str = "Authorization"
HEADER_IDEMPOTENCY_KEY: str = "Idempotency-Key"
HEADER_EXPECTED_SHA256: str = "X-Expected-Sha256"
HEADER_CONTENT_TYPE: str = "Content-Type"
HEADER_CONTENT_LENGTH: str = "Content-Length"
HEADER_ETAG: str = "ETag"
HEADER_CACHE_CONTROL: str = "Cache-Control"
ARTIFACT_CACHE_CONTROL: str = "immutable"


class DirectionStatus(StrEnum):
    """Lifecycle status of a Research Direction."""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    ACTIVE = "ACTIVE"
    DENIED = "DENIED"
    ARCHIVED = "ARCHIVED"


class RoleSeparationMode(StrEnum):
    NONE = "NONE"
    DOER_CHECKER = "DOER_CHECKER"
    STRICT_NODE = "STRICT_NODE"


class ProgressState(StrEnum):
    """Derived scheduling progress state for an open work item."""

    READY = "READY"
    WAITING = "WAITING"
    BLOCKED = "BLOCKED"


class WorkKind(StrEnum):
    """Pull-based lease work kinds across the 4 worker roles."""

    SEMANTIC_AUDIT = "SEMANTIC_AUDIT"
    EVIDENCE_RUN = "EVIDENCE_RUN"
    ACCEPTANCE_REVIEW = "ACCEPTANCE_REVIEW"
    ATTRIBUTION_REVIEW = "ATTRIBUTION_REVIEW"
    DISPUTE_REVIEW = "DISPUTE_REVIEW"
    REPIN_REVIEW = "REPIN_REVIEW"


class RepinStatus(StrEnum):
    OPEN = "OPEN"
    APPROVED = "APPROVED"
    DENIED = "DENIED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"


class DisputeStatus(StrEnum):
    """Lifecycle status of a Direction-scoped Dispute entity."""

    OPEN = "OPEN"
    DISMISSED = "DISMISSED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    UPHELD_ROLLBACK = "UPHELD_ROLLBACK"
    UPHELD_KILL = "UPHELD_KILL"


class GateSubmitOutcome(StrEnum):
    """Non-error gate decision outcome returned by lease submission."""

    PENDING = "PENDING"
    COMMIT = "COMMIT"


class AuditVerdict(StrEnum):
    """Binary gate verdict for Semantic Audit and Acceptance Review."""

    PASS = "PASS"
    FAIL = "FAIL"


class DisputeVerdict(StrEnum):
    """Adjudication verdict for Dispute Review."""

    DISMISS = "DISMISS"
    UPHOLD_ROLLBACK = "UPHOLD_ROLLBACK"
    UPHOLD_KILL = "UPHOLD_KILL"


class LineageDirection(StrEnum):
    """Traversal direction for `GET /api/v1/nodes/{node_id}/lineage`."""

    ANCESTORS = "ancestors"
    DESCENDANTS = "descendants"
    BOTH = "both"


class MetricAggregation(StrEnum):
    """Multi-evidencer aggregation rule for Direction-declared indexed metrics."""

    MEDIAN = "median"
    MEAN = "mean"
    MIN = "min"
    MAX = "max"


class LeaseStatus(StrEnum):
    """Derived lifecycle status of a work lease in observability queries."""

    ACTIVE = "active"
    COMPLETED = "completed"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"


class ActivityKind(StrEnum):
    """Unified event source discriminator for `GET /api/v1/activity`."""

    NODE_EVENT = "node_event"
    ATTESTATION = "attestation"
    DISPUTE = "dispute"
    LEASE = "lease"
    DIRECTION_EVENT = "direction_event"
    FRICTION = "friction"


class FrictionKind(StrEnum):
    """Kind of swarm friction entry recorded in the in-memory ring buffer."""

    HTTP_ERROR = "http_error"
    LEASE_RELEASED = "lease_released"


class DirectionEventKind(StrEnum):
    """Append-only audit event kind recorded in `direction_events`."""

    CREATED = "CREATED"
    APPROVED = "APPROVED"
    DENIED = "DENIED"
    ARCHIVED = "ARCHIVED"
    CONFIG_UPDATED = "CONFIG_UPDATED"


_TAGS: JsonSchema = {
    "type": "array",
    "uniqueItems": True,
    "items": {"type": "string", "minLength": 1},
}
_DELAY: JsonSchema = {"type": "number", "minimum": 0, "default": 0}
_SCHEDULING_FIELDS: dict[str, JsonSchema] = {
    "shadow_overlap_rate": {"type": "number", "minimum": 0, "maximum": 1, "default": 0},
    "scheduling_policies": {
        "type": "object",
        "propertyNames": {"enum": [k.value for k in WorkKind]},
        "additionalProperties": {
            "type": "string",
            "enum": ["OPEN_PICK", "BLIND_RANDOM", "DEALT_HAND"],
        },
    },
    "capability_tags": _TAGS,
    "require_worker_checkin": {"type": "boolean", "default": False},
    "dealt_hand_size": {"type": "integer", "minimum": 1, "default": 3},
    "dealt_hand_ttl_sec": {"type": "number", "exclusiveMinimum": 0, "default": 300},
    "shortlist_interval_sec": {"type": "number", "exclusiveMinimum": 0, "default": 30},
    "max_in_flight_per_sponsor": {"type": "integer", "minimum": 1, "default": 20},
    "indexed_summary_pointers": {
        "type": "array",
        "uniqueItems": True,
        "items": {"type": "string", "pattern": r"^(?:/(?:[^~/]|~[01])*)*$"},
    },
    "scope_rubric": {
        "type": "string",
        "default": "",
        "description": "Distinguish audit errors from empirical failures.",
    },
}

IMMUTABLE_DIRECTION_FIELDS: frozenset[str] = frozenset(
    {
        "direction_id",
        "title",
        "hypothesis_schema",
        "verification_rubric",
        "execution_profile",
        "acceptance_criteria",
        "indexed_metrics",
        "supersedes_direction_id",
        "required_evidence_count",
        "max_structural_parents",
        "max_void_depth",
        "allow_self_attestation",
        "role_separation_mode",
        "proposer_can_evidence",
        "required_acceptance_count",
        "credit_settlement_mode",
        "rejected_unseal_delay_sec",
        "blind_redacted_pointers",
        "blind_review_leases",
        "deterministic_verifier",
        *_SCHEDULING_FIELDS,
    }
)

MUTABLE_DIRECTION_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "stage_ttls",
        "acceptance_finality_delay_sec",
        "appeal_cooldown_sec",
        "dispute_ttl",
        "max_voids_per_node",
        "max_concurrent_leases",
        "max_lease_ttl",
        "description",
        "metadata",
    }
)


def _ref(schema_name: str) -> JsonSchema:
    return {"$ref": f"#/components/schemas/{schema_name}"}


# ---------------------------------------------------------------------------
# Common reusable component schemas
# ---------------------------------------------------------------------------

STAGE_TTLS_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["proposal_sec", "verified_sec", "evidenced_sec"],
    "properties": {
        "proposal_sec": {"type": "number", "exclusiveMinimum": 0},
        "verified_sec": {"type": "number", "exclusiveMinimum": 0},
        "evidenced_sec": {"type": "number", "exclusiveMinimum": 0},
    },
}

ARTIFACT_SLOT_SPEC_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "media_type", "max_bytes", "required"],
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "media_type": {"type": "string", "minLength": 1},
        "max_bytes": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_ARTIFACT_BYTES,
        },
        "required": {"type": "boolean"},
        "description": {"type": "string"},
    },
}

EXECUTION_PROFILE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["runner_type", "input_slots", "evidence_schema", "output_slots"],
    "properties": {
        "runner_type": {
            "type": "string",
            "minLength": 1,
            "description": "Opaque namespaced runner identifier.",
        },
        "input_slots": {
            "type": "array",
            "items": _ref("ArtifactSlotSpec"),
        },
        "evidence_schema": {
            "type": "object",
            "additionalProperties": True,
            "description": "JSON Schema validating submitted evidence payloads.",
        },
        "output_slots": {
            "type": "array",
            "items": _ref("ArtifactSlotSpec"),
        },
    },
}

INDEXED_METRIC_SPEC_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["pointer", "order"],
    "properties": {
        "pointer": {
            "type": "string",
            "minLength": 1,
            "description": "RFC 6901 JSON Pointer into evidence_payload.",
        },
        "order": {
            "type": "string",
            "enum": [o.value for o in MetricOrder],
        },
        "aggregation": {
            "type": "string",
            "enum": [a.value for a in MetricAggregation],
            "default": MetricAggregation.MEDIAN.value,
            "description": (
                "Multi-evidencer aggregation rule over present non-null numeric "
                "values (omit missing/null, never substitute 0, leave unindexed "
                "if all missing/null; even-count median is the arithmetic mean "
                "of the two middle values)."
            ),
        },
    },
}

ACCEPTANCE_CRITERIA_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": True,
    "description": (
        "Acceptance Gate review criteria. Only REVIEWER_LEASE is permitted; "
        "server-side AUTO_RULE is forbidden."
    ),
    "properties": {
        "mode": {
            "type": "string",
            "const": "REVIEWER_LEASE",
        },
    },
}

ARTIFACT_REF_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["slot", "sha256", "media_type", "size_bytes"],
    "properties": {
        "slot": {"type": "string", "minLength": 1},
        "sha256": {"type": "string", "pattern": SHA256_PATTERN},
        "media_type": {"type": "string", "minLength": 1},
        "size_bytes": {
            "type": "integer",
            "minimum": 0,
            "maximum": MAX_ARTIFACT_BYTES,
        },
    },
}

ARTIFACT_METADATA_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sha256", "media_type", "size_bytes", "created_at"],
    "properties": {
        "sha256": {"type": "string", "pattern": SHA256_PATTERN},
        "media_type": {"type": "string", "minLength": 1},
        "size_bytes": {
            "type": "integer",
            "minimum": 0,
            "maximum": MAX_ARTIFACT_BYTES,
        },
        "created_at": {"type": "number"},
    },
}

PINNED_PARENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["parent_node_id", "parent_tx_id"],
    "properties": {
        "parent_node_id": {"type": "string", "minLength": 1},
        "parent_tx_id": {"type": "string", "minLength": 1},
    },
}

PROPOSAL_INFORMATIONAL_EDGE_INPUT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["target_node_id", "relation"],
    "properties": {
        "target_node_id": {"type": "string", "minLength": 1},
        "relation": {
            "type": "string",
            "enum": [
                InformationalRelation.REVISES.value,
                InformationalRelation.PORTED_FROM.value,
            ],
        },
        "target_tx_id": {"type": ["string", "null"]},
    },
}

ACCEPTANCE_INFORMATIONAL_EDGE_INPUT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["target_node_id", "relation"],
    "properties": {
        "target_node_id": {"type": "string", "minLength": 1},
        "relation": {
            "type": "string",
            "enum": [
                InformationalRelation.SUPPORTS.value,
                InformationalRelation.CONTRADICTS.value,
            ],
        },
        "target_tx_id": {"type": ["string", "null"]},
    },
}

INFORMATIONAL_EDGE_RECORD_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "source_node_id",
        "source_direction_id",
        "target_node_id",
        "target_direction_id",
        "relation",
        "source_tx_id",
        "target_tx_id",
        "active",
    ],
    "properties": {
        "edge_id": {"type": "string", "minLength": 1},
        "source_node_id": {"type": "string", "minLength": 1},
        "source_direction_id": {"type": "string", "minLength": 1},
        "target_node_id": {"type": "string", "minLength": 1},
        "target_direction_id": {"type": "string", "minLength": 1},
        "relation": {
            "type": "string",
            "enum": [r.value for r in InformationalRelation],
        },
        "source_tx_id": {"type": "string", "minLength": 1},
        "target_tx_id": {"type": ["string", "null"]},
        "active": {"type": "boolean"},
    },
}

STRUCTURAL_EDGE_RECORD_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "parent_node_id",
        "parent_tx_id",
        "child_node_id",
        "direction_id",
        "lineage_kind",
        "pin_valid",
    ],
    "properties": {
        "parent_node_id": {"type": "string", "minLength": 1},
        "parent_tx_id": {"type": "string", "minLength": 1},
        "child_node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "lineage_kind": {
            "type": "string",
            "enum": [k.value for k in LineageKind],
        },
        "pin_valid": {"type": "boolean"},
    },
}

DISPUTES_SUMMARY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["open_count", "contested_tx_ids"],
    "properties": {
        "distinct_challenger_count": {"type": "integer", "minimum": 0},
        "oldest_dispute_age_sec": {"type": ["number", "null"]},
        "open_count": {"type": "integer", "minimum": 0},
        "contested_tx_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
}

BROKEN_PIN_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["node_id", "parent_node_id", "parent_tx_id"],
    "properties": {
        "node_id": {"type": "string", "minLength": 1},
        "parent_node_id": {"type": "string", "minLength": 1},
        "parent_tx_id": {"type": "string", "minLength": 1},
    },
}

TAINT_REPORT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tainted", "broken_pins"],
    "properties": {
        "tainted": {"type": "boolean"},
        "broken_pins": {
            "type": "array",
            "items": _ref("BrokenPin"),
        },
    },
}

REDO_STACK_METADATA_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "depth",
        "void_depth",
        "total_voids",
        "last_void_tx_id",
        "voided_tx_ids",
    ],
    "properties": {
        "depth": {"type": "integer", "minimum": 0},
        "void_depth": {"type": "integer", "minimum": 0},
        "total_voids": {"type": "integer", "minimum": 0},
        "last_void_tx_id": {"type": ["string", "null"]},
        "voided_tx_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
}

EVIDENCE_ATTESTATION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Committed evidence attestation for a node's active stage attempt. "
        "Committed PENDING attestations are preserved across temporary ancestor "
        "taint quarantine and invalidated on own-stage rollback via attempt_epoch."
    ),
    "required": [
        "evidence_payload",
        "output_artifacts",
        "submitted_at",
    ],
    "properties": {
        "attestation_id": {"type": "string", "minLength": 1},
        "actor_id": {"type": "string", "minLength": 1},
        "evidence_payload": {"type": "object", "additionalProperties": True},
        "output_artifacts": {
            "type": "array",
            "items": _ref("ArtifactRef"),
        },
        "receipt": {"type": ["object", "null"], "additionalProperties": True},
        "submitted_at": {"type": "number"},
        "attempt_epoch": {
            "type": "integer",
            "minimum": 1,
            "description": (
                "Monotonic node-local stage-attempt epoch; preserved during "
                "temporary ancestor quarantine and incremented when this node's "
                "own stage attempt is rolled back."
            ),
        },
    },
}

# ---------------------------------------------------------------------------
# NodeEvent discriminated union schemas
# ---------------------------------------------------------------------------

NODE_CREATED_EVENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "kind",
        "seq",
        "tx_id",
        "timestamp",
        "node_id",
        "direction_id",
        "lineage_kind",
        "parents",
        "payload_hash",
        "input_artifacts",
        "stage_ttl_sec",
    ],
    "properties": {
        "kind": {"type": "string", "const": EventKind.NODE_CREATED.value},
        "seq": {"type": "integer", "const": 1},
        "tx_id": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "actor_id": {"type": "string", "minLength": 1},
        "node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "lineage_kind": {
            "type": "string",
            "enum": [k.value for k in LineageKind],
        },
        "parents": {"type": "array", "items": _ref("PinnedParent")},
        "payload_hash": {"type": "string", "pattern": SHA256_PATTERN},
        "input_artifacts": {"type": "array", "items": _ref("ArtifactRef")},
        "stage_ttl_sec": {"type": ["number", "null"], "exclusiveMinimum": 0},
    },
}

STAGE_ADVANCED_EVENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "kind",
        "seq",
        "tx_id",
        "timestamp",
        "from_stage",
        "to_stage",
        "gate",
        "gate_receipt_hash",
        "artifact_refs",
        "stage_ttl_sec",
    ],
    "properties": {
        "kind": {"type": "string", "const": EventKind.STAGE_ADVANCED.value},
        "seq": {"type": "integer", "minimum": 2},
        "tx_id": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "actor_id": {"type": "string", "minLength": 1},
        "from_stage": {
            "type": "string",
            "enum": [
                NodeStage.PROPOSAL.value,
                NodeStage.VERIFIED.value,
                NodeStage.EVIDENCED.value,
            ],
        },
        "to_stage": {
            "type": "string",
            "enum": [
                NodeStage.VERIFIED.value,
                NodeStage.EVIDENCED.value,
                NodeStage.ACCEPTED.value,
            ],
        },
        "gate": {
            "type": "string",
            "enum": [
                GateType.SEMANTIC.value,
                GateType.EVIDENCE.value,
                GateType.ACCEPTANCE.value,
            ],
        },
        "gate_receipt_hash": {"type": "string", "pattern": SHA256_PATTERN},
        "artifact_refs": {"type": "array", "items": _ref("ArtifactRef")},
        "stage_ttl_sec": {"type": ["number", "null"], "exclusiveMinimum": 0},
    },
}

NODE_REJECTED_EVENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "kind",
        "seq",
        "tx_id",
        "timestamp",
        "from_stage",
        "gate",
        "reason_code",
        "gate_receipt_hash",
    ],
    "properties": {
        "kind": {"type": "string", "const": EventKind.NODE_REJECTED.value},
        "seq": {"type": "integer", "minimum": 2},
        "tx_id": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "actor_id": {"type": "string", "minLength": 1},
        "from_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage if s is not NodeStage.EXPIRED],
        },
        "gate": {
            "type": "string",
            "enum": [
                GateType.SEMANTIC.value,
                GateType.ACCEPTANCE.value,
                GateType.DISPUTE.value,
            ],
        },
        "reason_code": {"type": "string", "minLength": 1},
        "gate_receipt_hash": {"type": "string", "pattern": SHA256_PATTERN},
    },
}

TX_VOIDED_EVENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "kind",
        "seq",
        "tx_id",
        "timestamp",
        "target_tx_id",
        "reason_code",
        "gate_receipt_hash",
        "cooldown_sec",
        "restored_stage_ttl_sec",
    ],
    "properties": {
        "kind": {"type": "string", "const": EventKind.TX_VOIDED.value},
        "seq": {"type": "integer", "minimum": 2},
        "tx_id": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "actor_id": {"type": "string", "minLength": 1},
        "target_tx_id": {"type": "string", "minLength": 1},
        "reason_code": {"type": "string", "minLength": 1},
        "gate_receipt_hash": {"type": "string", "pattern": SHA256_PATTERN},
        "cooldown_sec": {"type": ["number", "null"], "minimum": 0},
        "restored_stage_ttl_sec": {"type": ["number", "null"], "exclusiveMinimum": 0},
    },
}

PARENT_REPINNED_PROPERTIES: dict[str, JsonSchema] = {
    "kind": {"type": "string", "const": EventKind.PARENT_REPINNED.value},
    "seq": {"type": "integer", "minimum": 2},
    "tx_id": {"type": "string", "minLength": 1},
    "timestamp": {"type": "number"},
    "actor_id": {"type": "string", "minLength": 1},
    "parent_node_id": {"type": "string", "minLength": 1},
    "old_parent_tx_id": {"type": "string", "minLength": 1},
    "new_parent_tx_id": {"type": "string", "minLength": 1},
    "gate": {"type": "string", "const": GateType.REPIN.value},
    "gate_receipt_hash": {"type": "string", "pattern": SHA256_PATTERN},
}

PARENT_REPINNED_EVENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "properties": PARENT_REPINNED_PROPERTIES,
    "required": [k for k in PARENT_REPINNED_PROPERTIES if k != "actor_id"],
}

NODE_EVENT_SCHEMA: JsonSchema = {
    "oneOf": [
        _ref("NodeCreatedEvent"),
        _ref("StageAdvancedEvent"),
        _ref("NodeRejectedEvent"),
        _ref("TxVoidedEvent"),
        _ref("ParentRepinnedEvent"),
    ],
    "discriminator": {
        "propertyName": "kind",
        "mapping": {
            EventKind.NODE_CREATED.value: "#/components/schemas/NodeCreatedEvent",
            EventKind.STAGE_ADVANCED.value: "#/components/schemas/StageAdvancedEvent",
            EventKind.NODE_REJECTED.value: "#/components/schemas/NodeRejectedEvent",
            EventKind.TX_VOIDED.value: "#/components/schemas/TxVoidedEvent",
            EventKind.PARENT_REPINNED.value: "#/components/schemas/ParentRepinnedEvent",
        },
    },
}

# ---------------------------------------------------------------------------
# Directions schemas
# ---------------------------------------------------------------------------

CREATE_DIRECTION_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "title",
        "hypothesis_schema",
        "verification_rubric",
        "execution_profile",
        "acceptance_criteria",
        "stage_ttls",
    ],
    "properties": {
        "direction_id": {
            "type": "string",
            "pattern": DIRECTION_ID_PATTERN,
        },
        "title": {"type": "string", "minLength": 1},
        "description": {"type": "string", "default": ""},
        "hypothesis_schema": {
            "type": "object",
            "additionalProperties": True,
        },
        "verification_rubric": {
            "type": ["object", "string"],
        },
        "execution_profile": _ref("ExecutionProfile"),
        "acceptance_criteria": _ref("AcceptanceCriteria"),
        "indexed_metrics": {
            "type": "object",
            "additionalProperties": _ref("IndexedMetricSpec"),
            "default": {},
        },
        "supersedes_direction_id": {"type": ["string", "null"], "default": None},
        "stage_ttls": _ref("StageTTLs"),
        "appeal_cooldown_sec": {"type": "number", "minimum": 0, "default": 0.0},
        "dispute_ttl": {"type": "number", "exclusiveMinimum": 0, "default": 86400.0},
        "max_void_depth": {"type": "integer", "minimum": 1, "default": 3},
        "max_voids_per_node": {"type": "integer", "minimum": 0, "default": 10},
        "max_concurrent_leases": {"type": "integer", "minimum": 1, "default": 1},
        "max_lease_ttl": {"type": "number", "exclusiveMinimum": 0, "default": 900.0},
        "required_evidence_count": {"type": "integer", "minimum": 1, "default": 1},
        "max_structural_parents": {"type": "integer", "minimum": 2, "default": 2},
        "allow_self_attestation": {"type": "boolean", "default": False},
        "role_separation_mode": {
            "type": "string",
            "enum": list(RoleSeparationMode),
            "default": "NONE",
        },
        "proposer_can_evidence": {"type": "boolean"},
        "required_acceptance_count": {"type": "integer", "enum": [1, 2], "default": 1},
        "credit_settlement_mode": {
            "type": "string",
            "enum": ["ON_TERMINAL", "TIMER_WITH_CLAWBACK"],
            "default": "ON_TERMINAL",
        },
        "rejected_unseal_delay_sec": {"type": "number", "minimum": 0, "default": 0},
        "blind_redacted_pointers": {
            "type": "array",
            "items": {"type": "string", "pattern": "^(?:/(?:[^~/]|~[01])*)*$"},
        },
        **_SCHEDULING_FIELDS,
        "acceptance_finality_delay_sec": _DELAY,
        "blind_review_leases": {"type": "boolean", "default": False},
        "deterministic_verifier": {
            "type": ["string", "null"],
            "minLength": 1,
            "default": None,
        },
        "metadata": {
            "type": "object",
            "additionalProperties": True,
            "default": {},
        },
    },
}

DIRECTION_LIFECYCLE_ACTION_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "reason": {"type": "string"},
    },
}

UPDATE_DIRECTION_CONFIG_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Prospective updates to admin-tunable operational knobs only. "
        "Semantic and execution contract fields are immutable and rejected."
    ),
    "properties": {
        "acceptance_finality_delay_sec": _DELAY,
        "stage_ttls": _ref("StageTTLs"),
        "appeal_cooldown_sec": {"type": "number", "minimum": 0},
        "dispute_ttl": {"type": "number", "exclusiveMinimum": 0},
        "max_voids_per_node": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Lowering max_voids_per_node transitions all OPEN disputes on "
                "nodes where total_voids >= current_policy.max_voids_per_node "
                "to SUPERSEDED (blocking both UPHOLD_ROLLBACK and UPHOLD_KILL "
                "uniformly) and invalidates their DISPUTE_REVIEW leases. "
                "Historical replay uses max(current_policy.max_voids_per_node, "
                "historical_void_count); raising the cap later never reopens "
                "SUPERSEDED disputes; forward progress remains allowed."
            ),
        },
        "max_concurrent_leases": {"type": "integer", "minimum": 1},
        "max_lease_ttl": {"type": "number", "exclusiveMinimum": 0},
        "description": {"type": "string"},
        "metadata": {"type": "object", "additionalProperties": True},
    },
}

DIRECTION_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "direction_id",
        "status",
        "title",
        "description",
        "created_by",
        "created_at",
        "updated_at",
        "supersedes_direction_id",
        "hypothesis_schema",
        "verification_rubric",
        "execution_profile",
        "acceptance_criteria",
        "indexed_metrics",
        "stage_ttls",
        "appeal_cooldown_sec",
        "dispute_ttl",
        "max_void_depth",
        "max_voids_per_node",
        "max_concurrent_leases",
        "max_lease_ttl",
        "required_evidence_count",
        "max_structural_parents",
        "allow_self_attestation",
        "metadata",
    ],
    "properties": {
        "direction_id": {"type": "string", "minLength": 1},
        "status": {
            "type": "string",
            "enum": [s.value for s in DirectionStatus],
        },
        "title": {"type": "string", "minLength": 1},
        "description": {"type": "string"},
        "created_by": {"type": "string", "minLength": 1},
        "created_at": {"type": "number"},
        "updated_at": {"type": "number"},
        "supersedes_direction_id": {"type": ["string", "null"]},
        "hypothesis_schema": {"type": "object", "additionalProperties": True},
        "verification_rubric": {"type": ["object", "string"]},
        "execution_profile": _ref("ExecutionProfile"),
        "acceptance_criteria": _ref("AcceptanceCriteria"),
        "indexed_metrics": {
            "type": "object",
            "additionalProperties": _ref("IndexedMetricSpec"),
        },
        "stage_ttls": _ref("StageTTLs"),
        "appeal_cooldown_sec": {"type": "number", "minimum": 0},
        "dispute_ttl": {"type": "number", "exclusiveMinimum": 0},
        "max_void_depth": {"type": "integer", "minimum": 1},
        "max_voids_per_node": {"type": "integer", "minimum": 0},
        "max_concurrent_leases": {"type": "integer", "minimum": 1},
        "max_lease_ttl": {"type": "number", "exclusiveMinimum": 0},
        "required_evidence_count": {"type": "integer", "minimum": 1},
        "max_structural_parents": {"type": "integer", "minimum": 2},
        "allow_self_attestation": {"type": "boolean"},
        "role_separation_mode": {
            "type": "string",
            "enum": list(RoleSeparationMode),
            "default": "NONE",
        },
        "proposer_can_evidence": {"type": "boolean"},
        "required_acceptance_count": {"type": "integer", "enum": [1, 2], "default": 1},
        "credit_settlement_mode": {
            "type": "string",
            "enum": ["ON_TERMINAL", "TIMER_WITH_CLAWBACK"],
            "default": "ON_TERMINAL",
        },
        "rejected_unseal_delay_sec": {"type": "number", "minimum": 0, "default": 0},
        "blind_redacted_pointers": {
            "type": "array",
            "items": {"type": "string", "pattern": "^(?:/(?:[^~/]|~[01])*)*$"},
        },
        **_SCHEDULING_FIELDS,
        "acceptance_finality_delay_sec": _DELAY,
        "blind_review_leases": {"type": "boolean"},
        "deterministic_verifier": {"type": ["string", "null"], "default": None},
        "metadata": {"type": "object", "additionalProperties": True},
    },
}

DIRECTION_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("DirectionResponse")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

# ---------------------------------------------------------------------------
# Nodes, Events, Frontier, Graph, Lineage, Subgraph, Edges, ExternalRefs
# ---------------------------------------------------------------------------

CREATE_NODE_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["lineage_kind", "parents", "payload"],
    "properties": {
        "lineage_kind": {
            "type": "string",
            "enum": [k.value for k in LineageKind],
        },
        "parents": {"type": "array", "items": _ref("PinnedParent")},
        "payload": {
            "type": "object",
            "additionalProperties": True,
            "description": "Hypothesis payload validated against hypothesis_schema.",
        },
        "input_artifacts": {
            "type": "array",
            "items": _ref("ArtifactRef"),
            "default": [],
        },
        "informational_edges": {
            "type": "array",
            "items": _ref("ProposalInformationalEdgeInput"),
            "default": [],
        },
        "external_refs": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "default": [],
        },
    },
}

NODE_SUMMARY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "node_id",
        "direction_id",
        "lineage_kind",
        "parents",
        "payload_hash",
        "base_stage",
        "effective_stage",
        "head_tx_id",
        "tainted",
        "disputes",
        "active_lease_count",
        "max_concurrent_leases",
        "stage_deadline",
        "cooldown_until",
        "metrics",
        "created_by",
        "created_at",
    ],
    "properties": {
        "summaries": {"type": "object", "additionalProperties": {"type": "string"}},
        "node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "lineage_kind": {
            "type": "string",
            "enum": [k.value for k in LineageKind],
        },
        "parents": {"type": "array", "items": _ref("PinnedParent")},
        "effective_parents": {"type": "array", "items": _ref("PinnedParent")},
        "payload_hash": {"type": "string", "pattern": SHA256_PATTERN},
        "base_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage if s is not NodeStage.EXPIRED],
        },
        "effective_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage],
        },
        "head_tx_id": {"type": "string", "minLength": 1},
        "tainted": {"type": "boolean"},
        "disputes": _ref("DisputesSummary"),
        "active_lease_count": {"type": "integer", "minimum": 0},
        "max_concurrent_leases": {"type": "integer", "minimum": 1},
        "stage_deadline": {"type": ["number", "null"]},
        "cooldown_until": {"type": ["number", "null"]},
        "metrics": {
            "type": "object",
            "additionalProperties": {"type": "number"},
        },
        "created_by": {"type": "string", "minLength": 1},
        "created_at": {"type": "number"},
    },
}

NODE_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("NodeSummary")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

FRONTIER_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("NodeSummary")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

GRAPH_NODE_SUMMARY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "node_id",
        "direction_id",
        "lineage_kind",
        "effective_stage",
        "head_tx_id",
        "tainted",
        "disputes",
        "metrics",
        "created_at",
    ],
    "properties": {
        "summaries": {"type": "object", "additionalProperties": {"type": "string"}},
        "node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "lineage_kind": {
            "type": "string",
            "enum": [k.value for k in LineageKind],
        },
        "effective_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage],
        },
        "head_tx_id": {"type": "string", "minLength": 1},
        "tainted": {"type": "boolean"},
        "disputes": _ref("DisputesSummary"),
        "metrics": {
            "type": "object",
            "additionalProperties": {"type": "number"},
        },
        "created_at": {"type": "number"},
    },
}

DIRECTION_GRAPH_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "direction_id",
        "generated_at",
        "nodes",
        "structural_edges",
        "informational_edges",
    ],
    "properties": {
        "direction_id": {"type": "string", "minLength": 1},
        "generated_at": {"type": "number"},
        "nodes": {"type": "array", "items": _ref("GraphNodeSummary")},
        "structural_edges": {
            "type": "array",
            "items": _ref("StructuralEdgeRecord"),
        },
        "informational_edges": {
            "type": "array",
            "items": _ref("InformationalEdgeRecord"),
        },
    },
}

NODE_DETAIL_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "node_id",
        "direction_id",
        "lineage_kind",
        "parents",
        "payload",
        "payload_hash",
        "input_artifacts",
        "output_artifacts",
        "evidence_attestations",
        "base_stage",
        "effective_stage",
        "head_tx_id",
        "active_chain",
        "redo_stack",
        "tainted",
        "taint_report",
        "disputes",
        "metrics",
        "informational_edges",
        "external_refs",
        "active_lease_count",
        "max_concurrent_leases",
        "stage_deadline",
        "cooldown_until",
        "created_by",
        "created_at",
    ],
    "properties": {
        "summaries": {"type": "object", "additionalProperties": {"type": "string"}},
        "disputable_tx_ids": _TAGS,
        "node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "lineage_kind": {
            "type": "string",
            "enum": [k.value for k in LineageKind],
        },
        "parents": {"type": "array", "items": _ref("PinnedParent")},
        "effective_parents": {"type": "array", "items": _ref("PinnedParent")},
        "payload": {"type": "object", "additionalProperties": True},
        "payload_hash": {"type": "string", "pattern": SHA256_PATTERN},
        "input_artifacts": {"type": "array", "items": _ref("ArtifactRef")},
        "output_artifacts": {"type": "array", "items": _ref("ArtifactRef")},
        "evidence_attestations": {
            "type": "array",
            "items": _ref("EvidenceAttestation"),
        },
        "base_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage if s is not NodeStage.EXPIRED],
        },
        "effective_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage],
        },
        "head_tx_id": {"type": "string", "minLength": 1},
        "active_chain": {"type": "array", "items": _ref("NodeEvent")},
        "redo_stack": _ref("RedoStackMetadata"),
        "tainted": {"type": "boolean"},
        "taint_report": _ref("TaintReport"),
        "disputes": _ref("DisputesSummary"),
        "metrics": {
            "type": "object",
            "additionalProperties": {"type": "number"},
        },
        "informational_edges": {
            "type": "array",
            "items": _ref("InformationalEdgeRecord"),
        },
        "external_refs": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "active_lease_count": {"type": "integer", "minimum": 0},
        "max_concurrent_leases": {"type": "integer", "minimum": 1},
        "stage_deadline": {"type": ["number", "null"]},
        "cooldown_until": {"type": ["number", "null"]},
        "created_by": {"type": "string", "minLength": 1},
        "created_at": {"type": "number"},
    },
}

NODE_EVENTS_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["node_id", "direction_id", "events"],
    "properties": {
        "node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "events": {"type": "array", "items": _ref("NodeEvent")},
    },
}

SUBGRAPH_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["seed_node_ids"],
    "properties": {
        "seed_node_ids": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1},
        },
        "depth": {"type": "integer", "minimum": 0, "maximum": 20, "default": 2},
        "include_informational": {"type": "boolean", "default": True},
        "include_cross_direction": {"type": "boolean", "default": False},
    },
}

SUBGRAPH_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "seed_node_ids",
        "nodes",
        "structural_edges",
        "informational_edges",
    ],
    "properties": {
        "seed_node_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "nodes": {"type": "array", "items": _ref("GraphNodeSummary")},
        "structural_edges": {
            "type": "array",
            "items": _ref("StructuralEdgeRecord"),
        },
        "informational_edges": {
            "type": "array",
            "items": _ref("InformationalEdgeRecord"),
        },
    },
}

EDGE_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {
            "type": "array",
            "items": _ref("InformationalEdgeRecord"),
        },
        "next_cursor": {"type": ["string", "null"]},
    },
}

EXTERNAL_REF_NODE_HIT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "node_id",
        "direction_id",
        "effective_stage",
        "tainted",
        "created_at",
    ],
    "properties": {
        "node_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "effective_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage],
        },
        "tainted": {"type": "boolean"},
        "created_at": {"type": "number"},
    },
}

EXTERNAL_REF_LOOKUP_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["canonical_uri", "items", "next_cursor"],
    "properties": {
        "canonical_uri": {"type": "string", "minLength": 1},
        "items": {"type": "array", "items": _ref("ExternalRefNodeHit")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

EXTERNAL_REF_SUMMARY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["canonical_uri", "node_count", "direction_ids"],
    "properties": {
        "canonical_uri": {"type": "string", "minLength": 1},
        "node_count": {"type": "integer", "minimum": 0},
        "direction_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
}

EXTERNAL_REF_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("ExternalRefSummary")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

EXTERNAL_REF_QUERY_RESPONSE_SCHEMA: JsonSchema = {
    "oneOf": [
        _ref("ExternalRefLookupResponse"),
        _ref("ExternalRefListResponse"),
    ],
}

# ---------------------------------------------------------------------------
# Unified Pull-Based Leases schemas
# ---------------------------------------------------------------------------

LEASE_CLAIM_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["work_kind", "worker_id"],
    "properties": {
        "target_node_id": {"type": "string", "minLength": 1},
        "opaque_work_id": {"type": "string", "minLength": 1},
        "work_kind": {
            "type": "string",
            "enum": [w.value for w in WorkKind],
        },
        "worker_id": {"type": "string", "minLength": 1},
        "direction_ids": {
            "type": ["array", "null"],
            "items": {"type": "string", "minLength": 1},
        },
        "runner_types": {
            "type": ["array", "null"],
            "items": {"type": "string", "minLength": 1},
        },
        "exclude_disputed": {"type": "boolean", "default": False},
        "requested_ttl_sec": {"type": ["number", "null"], "exclusiveMinimum": 0},
    },
}

LEASE_CLAIM_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "lease_id",
        "claim_token",
        "work_kind",
        "direction_id",
        "node_id",
        "dispute_id",
        "pinned_tx_id",
        "lease_until",
        "node",
        "artifacts",
        "disputes",
        "dispute",
    ],
    "properties": {
        "scope_rubric": {"type": "string"},
        "lease_id": {"type": "string", "minLength": 1},
        "claim_token": {"type": "string", "minLength": 1},
        "work_kind": {
            "type": "string",
            "enum": [w.value for w in WorkKind],
        },
        "direction_id": {"type": "string", "minLength": 1},
        "node_id": {"type": "string", "minLength": 1},
        "dispute_id": {"type": ["string", "null"]},
        "pinned_tx_id": {"type": "string", "minLength": 1},
        "lease_until": {"type": "number"},
        "node": {
            "oneOf": [
                _ref("NodeDetailResponse"),
                _ref("BlindedNodeResponse"),
                _ref("EvidenceWorkContext"),
            ]
        },
        "opaque_work_id": {"type": "string"},
        "payload": {"type": "object"},
        "repin": _ref("RepinResponse"),
        "artifacts": {"type": "array", "items": _ref("ArtifactRef")},
        "disputes": _ref("DisputesSummary"),
        "dispute": {
            "oneOf": [_ref("DisputeResponse"), {"type": "null"}],
        },
    },
}

LEASE_RENEW_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token"],
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "extend_sec": {"type": ["number", "null"], "exclusiveMinimum": 0},
    },
}

LEASE_RENEW_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["lease_id", "lease_until", "pinned_tx_id"],
    "properties": {
        "lease_id": {"type": "string", "minLength": 1},
        "lease_until": {"type": "number"},
        "pinned_tx_id": {"type": "string", "minLength": 1},
    },
}

SEMANTIC_AUDIT_SUBMISSION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token", "verdict", "rubric_receipt"],
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "verdict": {
            "type": "string",
            "enum": [v.value for v in AuditVerdict],
        },
        "rubric_receipt": {"type": "object", "additionalProperties": True},
        "reason_code": {"type": ["string", "null"]},
    },
}

EVIDENCE_RUN_SUBMISSION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token", "evidence_payload"],
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "evidence_payload": {"type": "object", "additionalProperties": True},
        "output_artifacts": {
            "type": "array",
            "items": _ref("ArtifactRef"),
            "default": [],
        },
        "receipt": {"type": ["object", "null"], "additionalProperties": True},
    },
}

ACCEPTANCE_REVIEW_SUBMISSION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token", "verdict", "review_receipt"],
    "if": {"properties": {"verdict": {"const": "PASS"}}},
    "then": {
        "properties": {"rejection_scope": False, "fault_attestation_indices": False}
    },
    "else": {"required": ["rejection_scope"]},
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "verdict": {
            "type": "string",
            "enum": [v.value for v in AuditVerdict],
        },
        "rejection_scope": {
            "enum": [
                "EMPIRICAL_FAILURE",
                "HYPOTHESIS_INVALID",
                "EVIDENCE_INVALID",
                "HYPOTHESIS_AND_EVIDENCE_INVALID",
                "UNDETERMINED",
            ]
        },
        "fault_attestation_indices": {
            "type": "array",
            "uniqueItems": True,
            "items": {"type": "integer", "minimum": 0},
        },
        "review_receipt": {"type": "object", "additionalProperties": True},
        "reason_code": {"type": ["string", "null"]},
        "informational_edges": {
            "type": "array",
            "items": _ref("AcceptanceInformationalEdgeInput"),
            "default": [],
        },
    },
}

ATTRIBUTION_REVIEW_SUBMISSION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token", "rejection_scope", "review_receipt"],
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "rejection_scope": {
            "type": "string",
            "enum": [
                "EMPIRICAL_FAILURE",
                "HYPOTHESIS_INVALID",
                "EVIDENCE_INVALID",
                "HYPOTHESIS_AND_EVIDENCE_INVALID",
                "UNDETERMINED",
            ],
        },
        "fault_attestation_indices": {
            "type": "array",
            "uniqueItems": True,
            "items": {"type": "integer", "minimum": 0},
        },
        "review_receipt": {"type": "object", "additionalProperties": True},
        "reason_code": {"type": ["string", "null"]},
    },
}

DISPUTE_REVIEW_SUBMISSION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token", "verdict", "reason_code", "adjudication_receipt"],
    "if": {"properties": {"verdict": {"const": "DISMISS"}}},
    "then": {"required": ["dismissal_kind"]},
    "else": {"not": {"required": ["dismissal_kind"]}},
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "verdict": {
            "type": "string",
            "enum": [v.value for v in DisputeVerdict],
        },
        "reason_code": {"type": "string", "minLength": 1},
        "adjudication_receipt": {"type": "object", "additionalProperties": True},
        "dismissal_kind": {"type": "string", "enum": ["GOOD_FAITH", "FRIVOLOUS"]},
    },
}

LEASE_SUBMIT_REQUEST_SCHEMA: JsonSchema = {
    "oneOf": [
        _ref("SemanticAuditSubmission"),
        _ref("EvidenceRunSubmission"),
        _ref("AcceptanceReviewSubmission"),
        _ref("AttributionReviewSubmission"),
        _ref("DisputeReviewSubmission"),
        _ref("RepinReviewSubmission"),
        _ref("InlineReviewSubmission"),
    ],
}

LEASE_SUBMIT_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["gate_outcome", "tx_ids", "effective_stage"],
    "properties": {
        "gate_outcome": {
            "type": "string",
            "enum": [o.value for o in GateSubmitOutcome],
        },
        "tx_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "effective_stage": {
            "type": "string",
            "enum": [s.value for s in NodeStage],
        },
        "submission_ref": {"type": ["string", "null"]},
        "attestation_id": {"type": ["string", "null"]},
        "dispute_status": {
            "type": ["string", "null"],
            "enum": [s.value for s in DisputeStatus] + [None],
        },
    },
}

LEASE_RELEASE_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claim_token", "reason"],
    "properties": {
        "claim_token": {"type": "string", "minLength": 1},
        "reason": {"type": "string", "minLength": 1},
        "retry_after_sec": {"type": "number", "minimum": 0, "default": 0.0},
    },
}

LEASE_RELEASE_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["lease_id", "released", "available_at"],
    "properties": {
        "lease_id": {"type": "string", "minLength": 1},
        "released": {"type": "boolean"},
        "available_at": {"type": "number"},
    },
}

# ---------------------------------------------------------------------------
# Disputes, Health & Dev-only Test Clock schemas
# ---------------------------------------------------------------------------

CREATE_DISPUTE_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["target_tx_id", "reason_code", "rationale"],
    "properties": {
        "target_tx_id": {"type": "string", "minLength": 1},
        "reason_code": {"type": "string", "minLength": 1},
        "rationale": {"type": "string", "minLength": 1},
        "evidence_artifacts": {
            "type": "array",
            "items": _ref("ArtifactRef"),
            "default": [],
        },
    },
}

DISPUTE_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "dispute_id",
        "direction_id",
        "node_id",
        "target_tx_id",
        "status",
        "reason_code",
        "rationale",
        "evidence_artifacts",
        "opened_at",
        "expires_at",
        "resolved_by",
        "resolved_at",
        "resolution_tx_ids",
        "resolution_reason_code",
    ],
    "properties": {
        "dispute_id": {"type": "string", "minLength": 1},
        "direction_id": {"type": "string", "minLength": 1},
        "node_id": {"type": "string", "minLength": 1},
        "target_tx_id": {"type": "string", "minLength": 1},
        "status": {
            "type": "string",
            "enum": [s.value for s in DisputeStatus],
        },
        "reason_code": {"type": "string", "minLength": 1},
        "rationale": {"type": "string", "minLength": 1},
        "evidence_artifacts": {
            "type": "array",
            "items": _ref("ArtifactRef"),
        },
        "opened_by": {"type": "string", "minLength": 1},
        "opened_at": {"type": "number"},
        "expires_at": {"type": "number"},
        "resolved_by": {"type": ["string", "null"]},
        "resolved_at": {"type": ["number", "null"]},
        "resolution_tx_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "resolution_reason_code": {"type": ["string", "null"]},
    },
}

DISPUTE_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("DisputeResponse")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

HEALTH_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "status",
        "protocol_version",
        "schema_version",
        "test_clock_enabled",
    ],
    "properties": {
        "status": {"type": "string", "const": "ok"},
        "protocol_version": {"type": "string", "minLength": 1},
        "schema_version": {"type": "string", "minLength": 1},
        "test_clock_enabled": {"type": "boolean"},
    },
}

TEST_CLOCK_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["now"],
    "properties": {
        "now": {
            "type": "number",
            "description": "Current persisted logical test-clock timestamp.",
        },
    },
}

TEST_CLOCK_ADVANCE_REQUEST_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["seconds"],
    "properties": {
        "seconds": {
            "type": "number",
            "minimum": 0,
            "description": (
                "Non-negative seconds to advance the persisted logical clock "
                "(0 is a valid no-op read returning advanced_by=0.0)."
            ),
        },
    },
}

TEST_CLOCK_ADVANCE_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["now", "advanced_by"],
    "properties": {
        "now": {"type": "number"},
        "advanced_by": {"type": "number", "minimum": 0},
    },
}

# ---------------------------------------------------------------------------
# Observability & Audit schemas (v0.1.1 additive)
# ---------------------------------------------------------------------------

ME_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["actor_id", "roles", "admin_direction_ids"],
    "properties": {
        "actor_id": {"type": "string", "minLength": 1},
        "roles": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "admin_direction_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
}

LEASE_SUMMARY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Read-only lease summary for observability queries. "
        "CRITICAL: never includes `claim_token`."
    ),
    "required": [
        "lease_id",
        "work_kind",
        "direction_id",
        "node_id",
        "dispute_id",
        "pinned_tx_id",
        "actor_id",
        "worker_id",
        "claimed_at",
        "lease_until",
        "stage_deadline",
        "invalidated_at",
        "completed",
        "status",
    ],
    "properties": {
        "lease_id": {"type": "string", "minLength": 1},
        "work_kind": {
            "type": "string",
            "enum": [w.value for w in WorkKind],
        },
        "direction_id": {"type": "string", "minLength": 1},
        "node_id": {"type": "string", "minLength": 1},
        "dispute_id": {"type": ["string", "null"]},
        "pinned_tx_id": {"type": "string", "minLength": 1},
        "actor_id": {"type": "string", "minLength": 1},
        "worker_id": {"type": "string", "minLength": 1},
        "claimed_at": {"type": "number"},
        "lease_until": {"type": "number"},
        "stage_deadline": {"type": ["number", "null"]},
        "invalidated_at": {"type": ["number", "null"]},
        "completed": {"type": "boolean"},
        "status": {
            "type": "string",
            "enum": [s.value for s in LeaseStatus],
        },
    },
}

LEASE_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("LeaseSummary")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

ACTIVITY_ITEM_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "id",
        "timestamp",
        "kind",
        "actor_id",
        "direction_id",
        "node_id",
        "lease_id",
        "dispute_id",
        "summary",
        "details",
    ],
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "kind": {
            "type": "string",
            "enum": [k.value for k in ActivityKind],
        },
        "actor_id": {"type": ["string", "null"]},
        "direction_id": {"type": ["string", "null"]},
        "node_id": {"type": ["string", "null"]},
        "lease_id": {"type": ["string", "null"]},
        "dispute_id": {"type": ["string", "null"]},
        "summary": {"type": "string"},
        "details": {"type": "object", "additionalProperties": True},
    },
}

ACTIVITY_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "next_cursor"],
    "properties": {
        "items": {"type": "array", "items": _ref("ActivityItem")},
        "next_cursor": {"type": ["string", "null"]},
    },
}

ACTOR_SUMMARY_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "actor_id",
        "event_count",
        "lease_count",
        "attestation_count",
        "dispute_count",
        "friction_count",
        "last_seen_at",
    ],
    "properties": {
        "actor_id": {"type": "string", "minLength": 1},
        "event_count": {"type": "integer", "minimum": 0},
        "lease_count": {"type": "integer", "minimum": 0},
        "attestation_count": {"type": "integer", "minimum": 0},
        "dispute_count": {"type": "integer", "minimum": 0},
        "friction_count": {"type": "integer", "minimum": 0},
        "last_seen_at": {"type": ["number", "null"]},
    },
}

ACTOR_LIST_RESPONSE_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {"type": "array", "items": _ref("ActorSummary")},
    },
}

FRICTION_EVENT_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Bounded in-memory swarm friction entry (4xx errors excluding 401 and "
        "lease RELEASE surrenders). Never contains Bearer tokens or claim_token."
    ),
    "required": [
        "id",
        "timestamp",
        "kind",
        "actor_id",
        "method",
        "path",
        "status_code",
        "error_code",
        "message",
        "direction_id",
        "node_id",
        "lease_id",
    ],
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "kind": {
            "type": "string",
            "enum": [k.value for k in FrictionKind],
        },
        "actor_id": {"type": "string", "minLength": 1},
        "method": {"type": "string"},
        "path": {"type": "string"},
        "status_code": {"type": "integer", "minimum": 0},
        "error_code": {"type": ["string", "null"]},
        "message": {"type": "string"},
        "direction_id": {"type": ["string", "null"]},
        "node_id": {"type": ["string", "null"]},
        "lease_id": {"type": ["string", "null"]},
        "retry_after_sec": {"type": ["number", "null"]},
    },
}

DOMAIN_NOTIFICATION_SCHEMA: JsonSchema = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Post-commit domain notification payload streamed as `event: domain` "
        "over `GET /api/v1/events/stream`."
    ),
    "required": [
        "event_type",
        "timestamp",
        "direction_id",
        "node_id",
        "tx_ids",
        "payload",
    ],
    "properties": {
        "event_type": {"type": "string", "minLength": 1},
        "timestamp": {"type": "number"},
        "direction_id": {"type": ["string", "null"]},
        "node_id": {"type": ["string", "null"]},
        "tx_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "payload": {"type": "object", "additionalProperties": True},
    },
}

# ---------------------------------------------------------------------------
# Frozen registry of all named component schemas
# ---------------------------------------------------------------------------


def _closed_object(properties: dict[str, JsonSchema], *required: str) -> JsonSchema:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(required),
    }


_ONBOARDING_TEXT = {"type": "string", "minLength": 1, "maxLength": 200}
_SCOPE_LIST = {
    "type": ["array", "null"],
    "items": _ONBOARDING_TEXT,
    "uniqueItems": True,
}
_EXPIRATION = {"type": "number", "exclusiveMinimum": 0}
_REPIN_FIELDS = {
    key: PARENT_REPINNED_PROPERTIES[key]
    for key in ("parent_node_id", "old_parent_tx_id", "new_parent_tx_id")
}
_TOKEN_METADATA_FIELDS = {
    "token_id": _ONBOARDING_TEXT,
    "actor_id": _ONBOARDING_TEXT,
    "label": _ONBOARDING_TEXT,
    "scopes": _SCOPE_LIST,
    "created_at": {"type": "number"},
    **dict.fromkeys(
        ("expires_at", "revoked_at", "last_used_at"), {"type": ["number", "null"]}
    ),
}
_REPIN_RESPONSE_FIELDS = {
    **_REPIN_FIELDS,
    **dict.fromkeys(
        ("repin_id", "node_id", "direction_id", "child_head_tx_id", "requested_by"),
        _ONBOARDING_TEXT,
    ),
    "rationale": {"type": "string"},
    "created_at": {"type": "number"},
    "expires_at": {"type": "number"},
    "status": {"type": "string", "enum": [status.value for status in RepinStatus]},
    "resolved_at": {"type": ["number", "null"]},
    **dict.fromkeys(
        ("resolved_by", "resolution_tx_id", "reason_code"), {"type": ["string", "null"]}
    ),
}
_BLIND_NODE_FIELDS = {
    "node_id": {"type": "string"},
    "direction_id": {"type": "string"},
    "payload": {"type": "object"},
    "input_artifacts": {"type": "array", "items": _ref("ArtifactRef")},
    "output_artifacts": {"type": "array", "items": _ref("ArtifactRef")},
    "evidence_attestations": {"type": "array", "items": {"type": "object"}},
    "metrics": {"type": "object", "additionalProperties": {"type": "number"}},
    "disputes": _ref("DisputesSummary"),
    "stage_deadline": {"type": ["number", "null"]},
}

_V02_COMPONENTS = {
    "ParentRepinnedEvent": PARENT_REPINNED_EVENT_SCHEMA,
    "CreateInviteRequest": _closed_object(
        {
            "label": _ONBOARDING_TEXT,
            "roles": {"type": "array", "items": _ONBOARDING_TEXT},
            "expires_in_sec": _EXPIRATION,
            "existing_actor_id": _ONBOARDING_TEXT,
        },
        "label",
        "roles",
        "expires_in_sec",
    ),
    "InviteResponse": _closed_object(
        {"invite_code": _ONBOARDING_TEXT, "invite_id": _ONBOARDING_TEXT},
        "invite_code",
    ),
    "AcceptInviteRequest": _closed_object(
        {
            "invite_code": _ONBOARDING_TEXT,
            "username": _ONBOARDING_TEXT,
        },
        "invite_code",
        "username",
    ),
    "RegisterUserRequest": _closed_object({"actor_id": _ONBOARDING_TEXT}, "actor_id"),
    "MintTokenRequest": _closed_object(
        {
            "label": _ONBOARDING_TEXT,
            "scopes": _SCOPE_LIST,
            "expires_in_sec": _EXPIRATION,
        },
        "label",
    ),
    "OnboardedUserResponse": _closed_object(
        {
            "actor_id": _ONBOARDING_TEXT,
            "token": _ONBOARDING_TEXT,
        },
        "actor_id",
        "token",
    ),
    "MintTokenResponse": _closed_object(
        {
            "token_id": _ONBOARDING_TEXT,
            "actor_id": _ONBOARDING_TEXT,
            "token": _ONBOARDING_TEXT,
        },
        "token_id",
        "actor_id",
        "token",
    ),
    "TokenMetadata": _closed_object(_TOKEN_METADATA_FIELDS, *_TOKEN_METADATA_FIELDS),
    "TokenListResponse": _closed_object(
        {
            "items": {"type": "array", "items": _ref("TokenMetadata")},
        },
        "items",
    ),
    "RepinRequest": _closed_object(
        {
            **_REPIN_FIELDS,
            "rationale": {"type": "string", "minLength": 1},
        },
        *_REPIN_FIELDS,
        "rationale",
    ),
    "RepinResponse": _closed_object(_REPIN_RESPONSE_FIELDS, *_REPIN_RESPONSE_FIELDS),
    "RepinListResponse": _closed_object(
        {
            "items": {"type": "array", "items": _ref("RepinResponse")},
            "next_cursor": {"type": ["string", "null"]},
        },
        "items",
        "next_cursor",
    ),
    "RepinReviewSubmission": _closed_object(
        {
            "claim_token": _ONBOARDING_TEXT,
            "verdict": {"type": "string", "enum": [v.value for v in AuditVerdict]},
            "target_parent_node_id": _ONBOARDING_TEXT,
            "old_parent_tx_id": _ONBOARDING_TEXT,
            "new_parent_tx_id": _ONBOARDING_TEXT,
            "diff_receipt": {"type": "object"},
            "reason_code": {"type": "string"},
        },
        "claim_token",
        "verdict",
        "target_parent_node_id",
        "old_parent_tx_id",
        "new_parent_tx_id",
        "diff_receipt",
    ),
    "InlineReviewSubmission": _closed_object(
        {
            "claim_token": _ONBOARDING_TEXT,
            "payload": _closed_object(
                {
                    "verdict": {
                        "type": "string",
                        "enum": [v.value for v in AuditVerdict],
                    },
                    "reason_code": {"type": "string"},
                    "rubric_receipt": {"type": "object"},
                    "review_receipt": {"type": "object"},
                    **{
                        name: ACCEPTANCE_REVIEW_SUBMISSION_SCHEMA["properties"][name]
                        for name in ("rejection_scope", "fault_attestation_indices")
                    },
                },
                "verdict",
            ),
        },
        "claim_token",
        "payload",
    ),
    "EvidenceWorkContext": {
        "oneOf": [
            _closed_object(
                {
                    k: _BLIND_NODE_FIELDS[k]
                    for k in (
                        "direction_id",
                        "payload",
                        "input_artifacts",
                        "stage_deadline",
                    )
                },
                "direction_id",
                "payload",
                "input_artifacts",
                "stage_deadline",
            ),
            _closed_object(
                {
                    k: v
                    for k, v in NODE_DETAIL_RESPONSE_SCHEMA["properties"].items()
                    if k not in ("evidence_attestations", "output_artifacts", "metrics")
                },
                "node_id",
                "payload",
                "input_artifacts",
                "direction_id",
                "active_chain",
            ),
        ]
    },
    "BlindedNodeResponse": _closed_object(_BLIND_NODE_FIELDS, *_BLIND_NODE_FIELDS),
    "ReputationResponse": _closed_object(
        {
            "sponsor_actor_id": _ONBOARDING_TEXT,
            "rep": {"type": ["number", "null"], "minimum": 0},
            "available_rep": {"type": ["number", "null"], "minimum": 0},
            "locked_rep": {"type": ["number", "null"], "minimum": 0},
            "epoch_gain": {"type": ["number", "null"], "minimum": 0},
            "epoch_gain_cap": {"type": ["number", "null"], "minimum": 0},
            "cooldown_until": {
                "type": ["number", "null"],
                "description": (
                    "Unix epoch timestamp until which sponsor review/claim "
                    "cooldown is active, or null if not in cooldown."
                ),
            },
        },
        "sponsor_actor_id",
        "rep",
    ),
    "AdminReputationSponsor": _closed_object(
        {
            "sponsor_actor_id": {"type": "string", "minLength": 1},
            "rep": {"type": "number", "minimum": 0},
            "pending_rep": {
                "type": "number",
                "minimum": 0,
                "description": (
                    "Provisional positive credits, including those awaiting a "
                    "decision or on hold. Excluded from rep."
                ),
            },
            "next_settlement_at": {
                "type": ["number", "null"],
                "description": (
                    "Earliest scheduled settlement in Unix seconds. "
                    "Null when no pending credit has a known date."
                ),
            },
            "locked_rep": {"type": "number", "minimum": 0},
            "available_rep": {"type": "number", "minimum": 0},
            "epoch_gain": {"type": "number", "minimum": 0},
            "cooldown_until": {"type": ["number", "null"]},
            "dismissal_streak": {"type": "integer", "minimum": 0},
            "created_at": {"type": "number"},
            "updated_at": {"type": "number"},
        },
        "sponsor_actor_id",
        "rep",
        "locked_rep",
        "available_rep",
        "epoch_gain",
        "cooldown_until",
        "dismissal_streak",
        "created_at",
        "updated_at",
    ),
    "AdminReputationResponse": _closed_object(
        {
            "reputation_config": {
                "type": ["object", "null"],
                "additionalProperties": True,
            },
            "scheduler_config": {
                "type": ["object", "null"],
                "additionalProperties": True,
            },
            "epoch_id": {"type": ["integer", "null"]},
            "sponsors": {
                "type": "array",
                "items": _ref("AdminReputationSponsor"),
            },
        },
        "reputation_config",
        "scheduler_config",
        "epoch_id",
        "sponsors",
    ),
    "RepLedgerEntry": _closed_object(
        {
            "id": {"type": "integer"},
            "sponsor_actor_id": {"type": "string", "minLength": 1},
            "kind": {"type": "string", "minLength": 1},
            "node_id": {"type": ["string", "null"]},
            "tx_id": {"type": ["string", "null"]},
            "gate": {"type": ["string", "null"]},
            "attestation_id": {"type": ["string", "null"]},
            "delta": {"type": "number"},
            "actual_slashed": {"type": "number"},
            "settle_at": {"type": ["number", "null"]},
            "ref_event_id": {"type": ["integer", "null"]},
            "created_at": {"type": "number"},
            "cause_tx_id": {"type": ["string", "null"]},
        },
        "id",
        "sponsor_actor_id",
        "kind",
        "node_id",
        "tx_id",
        "gate",
        "attestation_id",
        "delta",
        "actual_slashed",
        "settle_at",
        "ref_event_id",
        "created_at",
        "cause_tx_id",
    ),
    "AdminRepLedgerResponse": _closed_object(
        {
            "items": {"type": "array", "items": _ref("RepLedgerEntry")},
            "next_cursor": {"type": ["string", "null"]},
        },
        "items",
        "next_cursor",
    ),
    "ActorPairStat": _closed_object(
        {
            "sponsor_a": {"type": "string", "minLength": 1},
            "sponsor_b": {"type": "string", "minLength": 1},
            "count": {"type": "integer", "minimum": 0},
            "window_ts": {"type": "integer"},
        },
        "sponsor_a",
        "sponsor_b",
        "count",
        "window_ts",
    ),
    "AdminRepPairsResponse": _closed_object(
        {
            "epoch_id": {"type": ["integer", "null"]},
            "items": {"type": "array", "items": _ref("ActorPairStat")},
        },
        "epoch_id",
        "items",
    ),
    "CanaryDirectionSummary": _closed_object(
        {
            "direction_id": {"type": "string", "minLength": 1},
            "registered_count": {"type": "integer", "minimum": 0},
            "active_count": {"type": "integer", "minimum": 0},
            "inactive_count": {"type": "integer", "minimum": 0},
        },
        "direction_id",
        "registered_count",
        "active_count",
        "inactive_count",
    ),
    "AdminCanariesSummaryResponse": _closed_object(
        {
            "total_registered": {"type": "integer", "minimum": 0},
            "total_active": {"type": "integer", "minimum": 0},
            "total_canary_slashes": {"type": "integer", "minimum": 0},
            "total_canary_credits": {"type": "integer", "minimum": 0},
            "by_direction": {
                "type": "array",
                "items": _ref("CanaryDirectionSummary"),
            },
        },
        "total_registered",
        "total_active",
        "total_canary_slashes",
        "total_canary_credits",
        "by_direction",
    ),
    "WorkAssignmentSummary": _closed_object(
        {
            "item_id": {"type": "string", "minLength": 1},
            "work_kind": {
                "type": "string",
                "enum": [w.value for w in WorkKind],
            },
            "slot_idx": {"type": "integer", "minimum": 0},
            "assigned_sponsor_id": {"type": "string", "minLength": 1},
            "opaque_work_id": {"type": "string", "minLength": 1},
            "assigned_at": {"type": "number"},
            "expires_at": {"type": "number"},
            "status": {"type": "string", "minLength": 1},
        },
        "item_id",
        "work_kind",
        "slot_idx",
        "assigned_sponsor_id",
        "opaque_work_id",
        "assigned_at",
        "expires_at",
        "status",
    ),
    "RollbackExclusionSummary": _closed_object(
        {
            "node_id": {"type": "string", "minLength": 1},
            "tx_id": {"type": "string", "minLength": 1},
            "sponsor_actor_id": {"type": "string", "minLength": 1},
        },
        "node_id",
        "tx_id",
        "sponsor_actor_id",
    ),
    "PendingQuorumReviewer": _closed_object(
        {
            "actor_id": {"type": "string", "minLength": 1},
            "verdict": {"type": "string", "minLength": 1},
            "created_at": {"type": "number"},
        },
        "actor_id",
        "verdict",
        "created_at",
    ),
    "PendingQuorumEntry": _closed_object(
        {
            "node_id": {"type": "string", "minLength": 1},
            "direction_id": {"type": "string", "minLength": 1},
            "pinned_tx_id": {"type": "string", "minLength": 1},
            "required_acceptance_count": {"type": "integer", "minimum": 1},
            "votes_count": {"type": "integer", "minimum": 0},
            "pass_count": {"type": "integer", "minimum": 0},
            "fail_count": {"type": "integer", "minimum": 0},
            "reviewers": {
                "type": "array",
                "items": _ref("PendingQuorumReviewer"),
            },
        },
        "node_id",
        "direction_id",
        "pinned_tx_id",
        "required_acceptance_count",
        "votes_count",
        "pass_count",
        "fail_count",
        "reviewers",
    ),
    "AttributionReviewSummary": _closed_object(
        {
            "review_id": {"type": "string", "minLength": 1},
            "node_id": {"type": "string", "minLength": 1},
            "direction_id": {"type": "string", "minLength": 1},
            "rejection_tx_id": {"type": "string", "minLength": 1},
            "attempt_epoch": {"type": "integer", "minimum": 1},
            "status": {
                "type": "string",
                "enum": ["OPEN", "RESOLVED", "EXPIRED", "EXHAUSTED", "CANCELLED"],
            },
            "created_at": {"type": "number"},
            "deadline": {"type": "number"},
            "resolved_at": {"type": ["number", "null"]},
            "resolved_by": {"type": ["string", "null"]},
            "verdict_signers": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
        },
        "review_id",
        "node_id",
        "direction_id",
        "rejection_tx_id",
        "attempt_epoch",
        "status",
        "created_at",
        "deadline",
        "resolved_at",
        "resolved_by",
        "verdict_signers",
    ),
    "WorkProgressItem": _closed_object(
        {
            "item_id": {"type": "string", "minLength": 1},
            "node_id": {"type": "string", "minLength": 1},
            "direction_id": {"type": "string", "minLength": 1},
            "work_kind": {
                "type": "string",
                "enum": [w.value for w in WorkKind],
            },
            "stage": {
                "type": "string",
                "enum": [s.value for s in NodeStage],
            },
            "progress_state": {
                "type": "string",
                "enum": [p.value for p in ProgressState],
            },
            "eligible_sponsor_count": {"type": "integer", "minimum": 0},
            "available_sponsor_count": {"type": "integer", "minimum": 0},
            "queue_age_sec": {"type": "number", "minimum": 0},
            "stage_duration_sec": {"type": "number", "minimum": 0},
            "assignment_latency_sec": {"type": ["number", "null"], "minimum": 0},
        },
        "item_id",
        "node_id",
        "direction_id",
        "work_kind",
        "stage",
        "progress_state",
        "eligible_sponsor_count",
        "available_sponsor_count",
        "queue_age_sec",
        "stage_duration_sec",
        "assignment_latency_sec",
    ),
    "AdminSchedulerResponse": _closed_object(
        {
            "assignments": {
                "type": "array",
                "items": _ref("WorkAssignmentSummary"),
            },
            "rollback_exclusions": {
                "type": "array",
                "items": _ref("RollbackExclusionSummary"),
            },
            "pending_quorum": {
                "type": "array",
                "items": _ref("PendingQuorumEntry"),
            },
            "attribution_reviews": {
                "type": "array",
                "items": _ref("AttributionReviewSummary"),
            },
            "work_progress": {
                "type": "array",
                "items": _ref("WorkProgressItem"),
            },
        },
        "assignments",
        "rollback_exclusions",
        "pending_quorum",
        "attribution_reviews",
        "work_progress",
    ),
    "AdminAction": _closed_object(
        {
            "actor_id": _ONBOARDING_TEXT,
            "operation": _ONBOARDING_TEXT,
            "target": _ONBOARDING_TEXT,
            "result": _ONBOARDING_TEXT,
            "timestamp": {"type": "number"},
        },
        "actor_id",
        "operation",
        "target",
        "result",
        "timestamp",
    ),
    "AdminOverviewResponse": _closed_object(
        {
            "total_users": {"type": "integer", "minimum": 0},
            "active_users": {"type": "integer", "minimum": 0},
            "disabled_users": {"type": "integer", "minimum": 0},
            "active_leases": {"type": "integer", "minimum": 0},
            "pending_invites": {"type": "integer", "minimum": 0},
            "storage_bytes": {"type": "integer", "minimum": 0},
            "server_version": _ONBOARDING_TEXT,
            "warnings": {"type": "array", "items": {"type": "string"}},
            "recent_actions": {
                "type": "array",
                "items": _ref("AdminAction"),
                "maxItems": 20,
            },
        },
        "total_users",
        "active_users",
        "disabled_users",
        "active_leases",
        "pending_invites",
        "storage_bytes",
        "server_version",
        "warnings",
        "recent_actions",
    ),
    "AdminUserSummary": _closed_object(
        {
            "actor_id": {"type": "string", "minLength": 1},
            "display_name": {"type": "string", "minLength": 1},
            "roles": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "admin_direction_ids": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "invited_by": {"type": ["string", "null"]},
            "invited_count": {"type": "integer", "minimum": 0},
            "last_active_at": {"type": ["number", "null"]},
            "storage_bytes": {"type": "integer", "minimum": 0},
            "active_token_count": {"type": "integer", "minimum": 0},
            "created_at": {"type": "number"},
            "disabled_at": {"type": ["number", "null"]},
        },
        "actor_id",
        "display_name",
        "roles",
        "admin_direction_ids",
        "invited_by",
        "invited_count",
        "active_token_count",
        "created_at",
        "disabled_at",
    ),
    "AdminUserListResponse": _closed_object(
        {
            "total_users": {"type": "integer", "minimum": 0},
            "active_users": {"type": "integer", "minimum": 0},
            "disabled_users": {"type": "integer", "minimum": 0},
            "users": {"type": "array", "items": _ref("AdminUserSummary")},
        },
        "total_users",
        "active_users",
        "disabled_users",
        "users",
    ),
    "AdminDisableUserResponse": _closed_object(
        {
            "actor_id": {"type": "string", "minLength": 1},
            "disabled_at": {"type": "number"},
        },
        "actor_id",
        "disabled_at",
    ),
    "AdminInviteSummary": _closed_object(
        {
            "invite_id": _ONBOARDING_TEXT,
            "created_at": {"type": ["number", "null"]},
            "revoked_at": {"type": ["number", "null"]},
            "label": {"type": "string", "minLength": 1},
            "roles": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "created_by": {"type": ["string", "null"]},
            "existing_actor_id": {"type": ["string", "null"]},
            "used_by_actor_id": {"type": ["string", "null"]},
            "expires_at": {"type": "number"},
            "used_at": {"type": ["number", "null"]},
            "status": {
                "type": "string",
                "enum": ["active", "used", "expired", "revoked"],
            },
        },
        "label",
        "roles",
        "created_by",
        "existing_actor_id",
        "used_by_actor_id",
        "expires_at",
        "used_at",
        "status",
    ),
    "AdminInviteListResponse": _closed_object(
        {
            "invites": {"type": "array", "items": _ref("AdminInviteSummary")},
        },
        "invites",
    ),
    "TestReputationRequest": _closed_object(
        {
            "sponsor_actor_id": _ONBOARDING_TEXT,
            "rep": {"type": "number", "minimum": 0},
            "created_at": {"type": "number"},
        },
        "sponsor_actor_id",
        "rep",
    ),
    "TestReputationResponse": _closed_object(
        {
            "sponsor_actor_id": _ONBOARDING_TEXT,
            "rep": {"type": "number", "minimum": 0},
            "created_at": {"type": "number"},
        },
        "sponsor_actor_id",
        "rep",
        "created_at",
    ),
    "TestCanaryRequest": _closed_object(
        {
            "direction_id": _ONBOARDING_TEXT,
            "payload": {"type": "object"},
            "expected_verdict": {
                "type": "string",
                "enum": [v.value for v in AuditVerdict],
            },
        },
        "direction_id",
        "payload",
        "expected_verdict",
    ),
    "TestCanaryResponse": _closed_object(
        {
            "canary_id": _ONBOARDING_TEXT,
            "direction_id": _ONBOARDING_TEXT,
            "expected_verdict": {
                "type": "string",
                "enum": [v.value for v in AuditVerdict],
            },
        },
        "canary_id",
        "direction_id",
        "expected_verdict",
    ),
}


COMPONENT_SCHEMAS: Mapping[str, JsonSchema] = MappingProxyType(
    {
        "ErrorBody": ERROR_BODY_SCHEMA,
        "ErrorEnvelope": ERROR_ENVELOPE_SCHEMA,
        "StageTTLs": STAGE_TTLS_SCHEMA,
        "ArtifactSlotSpec": ARTIFACT_SLOT_SPEC_SCHEMA,
        "ExecutionProfile": EXECUTION_PROFILE_SCHEMA,
        "IndexedMetricSpec": INDEXED_METRIC_SPEC_SCHEMA,
        "AcceptanceCriteria": ACCEPTANCE_CRITERIA_SCHEMA,
        "ArtifactRef": ARTIFACT_REF_SCHEMA,
        "ArtifactMetadata": ARTIFACT_METADATA_SCHEMA,
        "PinnedParent": PINNED_PARENT_SCHEMA,
        "ProposalInformationalEdgeInput": PROPOSAL_INFORMATIONAL_EDGE_INPUT_SCHEMA,
        "AcceptanceInformationalEdgeInput": ACCEPTANCE_INFORMATIONAL_EDGE_INPUT_SCHEMA,
        "InformationalEdgeRecord": INFORMATIONAL_EDGE_RECORD_SCHEMA,
        "StructuralEdgeRecord": STRUCTURAL_EDGE_RECORD_SCHEMA,
        "DisputesSummary": DISPUTES_SUMMARY_SCHEMA,
        "BrokenPin": BROKEN_PIN_SCHEMA,
        "TaintReport": TAINT_REPORT_SCHEMA,
        "RedoStackMetadata": REDO_STACK_METADATA_SCHEMA,
        "EvidenceAttestation": EVIDENCE_ATTESTATION_SCHEMA,
        "NodeCreatedEvent": NODE_CREATED_EVENT_SCHEMA,
        "StageAdvancedEvent": STAGE_ADVANCED_EVENT_SCHEMA,
        "NodeRejectedEvent": NODE_REJECTED_EVENT_SCHEMA,
        "TxVoidedEvent": TX_VOIDED_EVENT_SCHEMA,
        "NodeEvent": NODE_EVENT_SCHEMA,
        "CreateDirectionRequest": CREATE_DIRECTION_REQUEST_SCHEMA,
        "DirectionLifecycleActionRequest": DIRECTION_LIFECYCLE_ACTION_REQUEST_SCHEMA,
        "UpdateDirectionConfigRequest": UPDATE_DIRECTION_CONFIG_REQUEST_SCHEMA,
        "DirectionResponse": DIRECTION_RESPONSE_SCHEMA,
        "DirectionListResponse": DIRECTION_LIST_RESPONSE_SCHEMA,
        "CreateNodeRequest": CREATE_NODE_REQUEST_SCHEMA,
        "NodeSummary": NODE_SUMMARY_SCHEMA,
        "NodeListResponse": NODE_LIST_RESPONSE_SCHEMA,
        "FrontierResponse": FRONTIER_RESPONSE_SCHEMA,
        "GraphNodeSummary": GRAPH_NODE_SUMMARY_SCHEMA,
        "DirectionGraphResponse": DIRECTION_GRAPH_RESPONSE_SCHEMA,
        "NodeDetailResponse": NODE_DETAIL_RESPONSE_SCHEMA,
        "NodeEventsResponse": NODE_EVENTS_RESPONSE_SCHEMA,
        "SubgraphRequest": SUBGRAPH_REQUEST_SCHEMA,
        "SubgraphResponse": SUBGRAPH_RESPONSE_SCHEMA,
        "EdgeListResponse": EDGE_LIST_RESPONSE_SCHEMA,
        "ExternalRefNodeHit": EXTERNAL_REF_NODE_HIT_SCHEMA,
        "ExternalRefLookupResponse": EXTERNAL_REF_LOOKUP_RESPONSE_SCHEMA,
        "ExternalRefSummary": EXTERNAL_REF_SUMMARY_SCHEMA,
        "ExternalRefListResponse": EXTERNAL_REF_LIST_RESPONSE_SCHEMA,
        "ExternalRefQueryResponse": EXTERNAL_REF_QUERY_RESPONSE_SCHEMA,
        "WorkerCheckinRequest": _closed_object(
            {
                "runner_types": _TAGS,
                "capability_tags": _TAGS,
                "free_slots": {"type": "integer", "minimum": 0},
                "ttl_sec": {
                    "type": "number",
                    "minimum": 60,
                    "maximum": 120,
                    "default": 90,
                },
            },
            "runner_types",
            "capability_tags",
            "free_slots",
        ),
        "WorkerCheckinResponse": _closed_object(
            {"expires_at": {"type": "number"}}, "expires_at"
        ),
        "WorkPreviewResponse": _closed_object(
            {
                "items": {
                    "type": "array",
                    "items": _closed_object(
                        {
                            "opaque_work_id": {"type": "string"},
                            "payload": {"type": "object"},
                            "node_id": {"type": "string"},
                        },
                        "opaque_work_id",
                        "payload",
                    ),
                }
            },
            "items",
        ),
        "LeaseClaimRequest": LEASE_CLAIM_REQUEST_SCHEMA,
        "LeaseClaimResponse": LEASE_CLAIM_RESPONSE_SCHEMA,
        "LeaseRenewRequest": LEASE_RENEW_REQUEST_SCHEMA,
        "LeaseRenewResponse": LEASE_RENEW_RESPONSE_SCHEMA,
        "SemanticAuditSubmission": SEMANTIC_AUDIT_SUBMISSION_SCHEMA,
        "EvidenceRunSubmission": EVIDENCE_RUN_SUBMISSION_SCHEMA,
        "AcceptanceReviewSubmission": ACCEPTANCE_REVIEW_SUBMISSION_SCHEMA,
        "AttributionReviewSubmission": ATTRIBUTION_REVIEW_SUBMISSION_SCHEMA,
        "DisputeReviewSubmission": DISPUTE_REVIEW_SUBMISSION_SCHEMA,
        "LeaseSubmitRequest": LEASE_SUBMIT_REQUEST_SCHEMA,
        "LeaseSubmitResponse": LEASE_SUBMIT_RESPONSE_SCHEMA,
        "LeaseReleaseRequest": LEASE_RELEASE_REQUEST_SCHEMA,
        "LeaseReleaseResponse": LEASE_RELEASE_RESPONSE_SCHEMA,
        "CreateDisputeRequest": CREATE_DISPUTE_REQUEST_SCHEMA,
        "DisputeResponse": DISPUTE_RESPONSE_SCHEMA,
        "DisputeListResponse": DISPUTE_LIST_RESPONSE_SCHEMA,
        "HealthResponse": HEALTH_RESPONSE_SCHEMA,
        "TestClockResponse": TEST_CLOCK_RESPONSE_SCHEMA,
        "TestClockAdvanceRequest": TEST_CLOCK_ADVANCE_REQUEST_SCHEMA,
        "TestClockAdvanceResponse": TEST_CLOCK_ADVANCE_RESPONSE_SCHEMA,
        "MeResponse": ME_RESPONSE_SCHEMA,
        "LeaseSummary": LEASE_SUMMARY_SCHEMA,
        "LeaseListResponse": LEASE_LIST_RESPONSE_SCHEMA,
        "ActivityItem": ACTIVITY_ITEM_SCHEMA,
        "ActivityListResponse": ACTIVITY_LIST_RESPONSE_SCHEMA,
        "ActorSummary": ACTOR_SUMMARY_SCHEMA,
        "ActorListResponse": ACTOR_LIST_RESPONSE_SCHEMA,
        "FrictionEvent": FRICTION_EVENT_SCHEMA,
        "DomainNotification": DOMAIN_NOTIFICATION_SCHEMA,
        **_V02_COMPONENTS,
    }
)


# ---------------------------------------------------------------------------
# Endpoint specification table (single source of truth for OpenAPI 3.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QueryParamSpec:
    """Query parameter metadata for an API endpoint."""

    name: str
    schema: JsonSchema
    required: bool = False
    description: str = ""


@dataclass(frozen=True, slots=True)
class HeaderParamSpec:
    """Header parameter metadata for an API endpoint."""

    name: str
    schema: JsonSchema
    required: bool = False
    description: str = ""


@dataclass(frozen=True, slots=True)
class EndpointSchemaSpec:
    """Frozen wire contract metadata for one `/api/v1/*` endpoint."""

    method: str
    path: str
    operation_id: str
    tag: str
    summary: str
    request_schema: str | None = None
    request_required: bool = True
    request_content_type: str = "application/json"
    success_statuses: tuple[int, ...] = (200,)
    response_schema: str | None = None
    response_content_type: str = "application/json"
    empty_response_statuses: tuple[int, ...] = ()
    error_codes: tuple[ApiErrorCode, ...] = ()
    auth_required: bool = True
    supports_idempotency: bool = False
    idempotency_required: bool = False
    path_params: tuple[tuple[str, str], ...] = ()
    query_params: tuple[QueryParamSpec, ...] = ()
    header_params: tuple[HeaderParamSpec, ...] = ()
    response_headers: tuple[tuple[str, str], ...] = ()
    dev_only: bool = False


_CURSOR_PARAMS: tuple[QueryParamSpec, ...] = (
    QueryParamSpec(
        name="cursor",
        schema={"type": "string"},
        description="Opaque pagination cursor from prior response.",
    ),
    QueryParamSpec(
        name="limit",
        schema={
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_PAGE_LIMIT,
            "default": DEFAULT_PAGE_LIMIT,
        },
        description="Maximum number of items per page (default 50, max 200).",
    ),
)

_COMMON_AUTH_ERRORS: tuple[ApiErrorCode, ...] = (
    ApiErrorCode.UNAUTHORIZED,
    ApiErrorCode.FORBIDDEN,
    ApiErrorCode.RATE_LIMITED,
)

_V02_WRITE_ERRORS = (
    *_COMMON_AUTH_ERRORS,
    ApiErrorCode.SCHEMA_VALIDATION_FAILED,
    ApiErrorCode.IDEMPOTENCY_CONFLICT,
    ApiErrorCode.NOT_FOUND,
)
_GOVERNANCE_HEADERS = (
    HeaderParamSpec(
        name="AVGRS-Governance",
        schema={"type": "string", "enum": ["extended"]},
        required=False,
        description="Include v0.2.5 governance metadata. Always enabled in beta.",
    ),
)
_V02_ENDPOINTS = (
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/admin/invites",
        "createInvite",
        "Onboarding",
        "Mint a one-time invitation.",
        request_schema="CreateInviteRequest",
        success_statuses=(201,),
        response_schema="InviteResponse",
        header_params=_GOVERNANCE_HEADERS,
        supports_idempotency=True,
        error_codes=_V02_WRITE_ERRORS,
    ),
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/invites/accept",
        "acceptInvite",
        "Onboarding",
        "Accept an invitation and return a personal access token once.",
        request_schema="AcceptInviteRequest",
        success_statuses=(201,),
        response_schema="OnboardedUserResponse",
        auth_required=False,
        supports_idempotency=True,
        error_codes=_V02_WRITE_ERRORS,
    ),
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/auth/register",
        "registerUser",
        "Onboarding",
        "Create an account when prototype registration is enabled.",
        request_schema="RegisterUserRequest",
        success_statuses=(201,),
        response_schema="OnboardedUserResponse",
        auth_required=False,
        supports_idempotency=True,
        error_codes=_V02_WRITE_ERRORS,
    ),
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/me/tokens",
        "mintToken",
        "Onboarding",
        "Mint a personal access token and return its secret once.",
        request_schema="MintTokenRequest",
        success_statuses=(201,),
        response_schema="MintTokenResponse",
        supports_idempotency=True,
        error_codes=_V02_WRITE_ERRORS,
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/me/tokens",
        "listTokens",
        "Onboarding",
        "List personal access token metadata.",
        response_schema="TokenListResponse",
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.NOT_FOUND),
    ),
    EndpointSchemaSpec(
        "DELETE",
        f"{API_PREFIX}/me/tokens/{{token_id}}",
        "revokeToken",
        "Onboarding",
        "Immediately revoke a personal access token.",
        success_statuses=(204,),
        path_params=(("token_id", "Token identifier."),),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
        ),
    ),
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/nodes/{{node_id}}/repins",
        "requestRepin",
        "Re-pins",
        "Request review of a replacement structural acceptance pin.",
        request_schema="RepinRequest",
        success_statuses=(201,),
        response_schema="RepinResponse",
        supports_idempotency=True,
        path_params=(("node_id", "Child node identifier."),),
        error_codes=(
            *_V02_WRITE_ERRORS,
            ApiErrorCode.PARENT_NOT_ACCEPTED,
            ApiErrorCode.PARENT_TAINTED,
            ApiErrorCode.STAGE_INVALIDATED,
            ApiErrorCode.INVALID_POLICY,
        ),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/nodes/{{node_id}}/repins",
        "listRepins",
        "Re-pins",
        "List structural re-pin requests.",
        response_schema="RepinListResponse",
        path_params=(("node_id", "Child node identifier."),),
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.NOT_FOUND),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/repins",
        "listAllRepins",
        "Re-pins",
        "List structural re-pin requests across Directions with filters.",
        response_schema="RepinListResponse",
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by Direction identifier.",
            ),
            QueryParamSpec(
                name="status",
                schema={"type": "string", "enum": [s.value for s in RepinStatus]},
                description="Filter by RepinStatus.",
            ),
            QueryParamSpec(
                name="node_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by child node_id.",
            ),
            *_CURSOR_PARAMS,
        ),
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.SCHEMA_VALIDATION_FAILED),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/reputation",
        "adminGetReputation",
        "Admin",
        "List sponsor reputation balances and active reputation/scheduler configs.",
        response_schema="AdminReputationResponse",
        auth_required=True,
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=_COMMON_AUTH_ERRORS,
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/reputation/ledger",
        "adminListRepLedger",
        "Admin",
        "List append-only reputation ledger entries with cursor pagination.",
        response_schema="AdminRepLedgerResponse",
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="sponsor_actor_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by sponsor_actor_id.",
            ),
            QueryParamSpec(
                name="kind",
                schema={"type": "string", "minLength": 1},
                description="Filter by reputation ledger event kind.",
            ),
            QueryParamSpec(
                name="node_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by node_id.",
            ),
            *_CURSOR_PARAMS,
        ),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.SCHEMA_VALIDATION_FAILED),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/reputation/pairs",
        "adminListRepPairs",
        "Admin",
        "List pairwise interaction counts for diminishing-returns diagnostics.",
        response_schema="AdminRepPairsResponse",
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="limit",
                schema={
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PAGE_LIMIT,
                    "default": MAX_PAGE_LIMIT,
                },
                description="Maximum number of sponsor pairs to return (max 200).",
            ),
        ),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.SCHEMA_VALIDATION_FAILED),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/canaries/summary",
        "adminGetCanariesSummary",
        "Admin",
        "Aggregate canary counts and slash/credit totals without canary identities.",
        response_schema="AdminCanariesSummaryResponse",
        auth_required=True,
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=_COMMON_AUTH_ERRORS,
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/scheduler",
        "adminGetScheduler",
        "Admin",
        "Inspect active work assignments, rollback exclusions, and pending quorum.",
        response_schema="AdminSchedulerResponse",
        auth_required=True,
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=_COMMON_AUTH_ERRORS,
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/overview",
        "adminOverview",
        "Admin",
        "Summarize accounts, leases, storage and recent administrative actions.",
        response_schema="AdminOverviewResponse",
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.NOT_FOUND),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/users/{{actor_id}}/tokens",
        "adminListUserTokens",
        "Admin",
        "List a participant's personal access token metadata.",
        response_schema="TokenListResponse",
        path_params=(("actor_id", "Target user actor identifier."),),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.NOT_FOUND),
    ),
    EndpointSchemaSpec(
        "DELETE",
        f"{API_PREFIX}/admin/users/{{actor_id}}/tokens/{{token_id}}",
        "adminRevokeUserToken",
        "Admin",
        "Revoke one participant token while protecting administrator access.",
        success_statuses=(204,),
        path_params=(
            ("actor_id", "Target user actor identifier."),
            ("token_id", "Token identifier."),
        ),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
        ),
    ),
    EndpointSchemaSpec(
        "DELETE",
        f"{API_PREFIX}/admin/invites/{{invite_id}}",
        "adminRevokeInvite",
        "Admin",
        "Revoke a pending invitation by its non-secret identifier.",
        success_statuses=(204,),
        path_params=(("invite_id", "Invitation identifier."),),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
        ),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/users",
        "adminListUsers",
        "Admin",
        "List platform users, invitation attribution, and active token counts.",
        response_schema="AdminUserListResponse",
        header_params=_GOVERNANCE_HEADERS,
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="invited_by",
                schema={"type": "string", "minLength": 1},
                description="Filter users invited by this actor_id.",
            ),
        ),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
    ),
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/admin/users/{{actor_id}}/disable",
        "adminDisableUser",
        "Admin",
        "Idempotently disable a user account (self-disable forbidden).",
        response_schema="AdminDisableUserResponse",
        auth_required=True,
        path_params=(("actor_id", "Target user actor identifier."),),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
        ),
    ),
    EndpointSchemaSpec(
        "GET",
        f"{API_PREFIX}/admin/invites",
        "adminListInvites",
        "Admin",
        "List non-secret invitation metadata and redemption status.",
        response_schema="AdminInviteListResponse",
        header_params=_GOVERNANCE_HEADERS,
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="created_by",
                schema={"type": "string", "minLength": 1},
                description="Filter invites created by this actor_id.",
            ),
        ),
        response_headers=((HEADER_CACHE_CONTROL, 'Always `"no-store"`.'),),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
    ),
)

ENDPOINT_SPECS: tuple[EndpointSchemaSpec, ...] = (
    EndpointSchemaSpec(
        "POST",
        f"{API_PREFIX}/workers/checkin",
        "checkinWorker",
        "Leases",
        "Report worker capabilities and available capacity.",
        request_schema="WorkerCheckinRequest",
        response_schema="WorkerCheckinResponse",
        error_codes=(*_COMMON_AUTH_ERRORS, ApiErrorCode.SCHEMA_VALIDATION_FAILED),
    ),
    *(
        EndpointSchemaSpec(
            "GET",
            f"{API_PREFIX}/leases/{suffix}",
            operation,
            "Leases",
            summary,
            response_schema="WorkPreviewResponse",
            query_params=(
                QueryParamSpec(
                    "direction_id", {"type": "string", "minLength": 1}, required=True
                ),
                QueryParamSpec(
                    "work_kind",
                    {"type": "string", "enum": [w.value for w in WorkKind]},
                    required=True,
                ),
            ),
            error_codes=(
                *_COMMON_AUTH_ERRORS,
                ApiErrorCode.NOT_FOUND,
                ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ),
        )
        for suffix, operation, summary in (
            ("hand", "getHand", "Fetch a sponsor's persistent DEALT_HAND previews."),
            ("open", "listOpenWork", "Preview eligible anonymized OPEN_PICK work."),
        )
    ),
    # ---- Directions ----
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/directions",
        operation_id="createDirection",
        tag="Directions",
        summary="Register a Research Direction.",
        request_schema="CreateDirectionRequest",
        success_statuses=(201,),
        response_schema="DirectionResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.INVALID_POLICY,
            ApiErrorCode.INVALID_POINTER,
            ApiErrorCode.INVALID_TRANSITION,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/directions",
        operation_id="listDirections",
        tag="Directions",
        summary="List Research Directions with optional status/runner filters.",
        success_statuses=(200,),
        response_schema="DirectionListResponse",
        error_codes=(
            ApiErrorCode.UNAUTHORIZED,
            ApiErrorCode.RATE_LIMITED,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        auth_required=False,
        query_params=(
            QueryParamSpec(
                name="status",
                schema={
                    "type": "string",
                    "enum": [s.value for s in DirectionStatus],
                },
                description="Filter by Direction lifecycle status.",
            ),
            QueryParamSpec(
                name="runner_type",
                schema={"type": "string", "minLength": 1},
                description="Filter by execution_profile.runner_type.",
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/directions/{{direction_id}}",
        operation_id="getDirection",
        tag="Directions",
        summary="Fetch a Direction's immutable contract and operational config.",
        success_statuses=(200,),
        response_schema="DirectionResponse",
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("direction_id", "Unique Direction identifier."),),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/directions/{{direction_id}}/approve",
        operation_id="approveDirection",
        tag="Directions",
        summary="Approve a PENDING_APPROVAL Direction into ACTIVE.",
        request_schema="DirectionLifecycleActionRequest",
        request_required=False,
        success_statuses=(200,),
        response_schema="DirectionResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        path_params=(("direction_id", "Unique Direction identifier."),),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/directions/{{direction_id}}/deny",
        operation_id="denyDirection",
        tag="Directions",
        summary="Deny a PENDING_APPROVAL Direction into DENIED.",
        request_schema="DirectionLifecycleActionRequest",
        request_required=False,
        success_statuses=(200,),
        response_schema="DirectionResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        path_params=(("direction_id", "Unique Direction identifier."),),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/directions/{{direction_id}}/archive",
        operation_id="archiveDirection",
        tag="Directions",
        summary="Archive an ACTIVE Direction into ARCHIVED (blocks new proposals).",
        request_schema="DirectionLifecycleActionRequest",
        request_required=False,
        success_statuses=(200,),
        response_schema="DirectionResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_TRANSITION,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        path_params=(("direction_id", "Unique Direction identifier."),),
    ),
    EndpointSchemaSpec(
        method="PATCH",
        path=f"{API_PREFIX}/directions/{{direction_id}}/config",
        operation_id="updateDirectionConfig",
        tag="Directions",
        summary="Prospectively update admin-tunable operational knobs only.",
        request_schema="UpdateDirectionConfigRequest",
        success_statuses=(200,),
        response_schema="DirectionResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.IMMUTABLE_FIELD,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.INVALID_POLICY,
        ),
        path_params=(("direction_id", "Unique Direction identifier."),),
    ),
    # ---- Content-Addressed Artifact Store ----
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/artifacts",
        operation_id="uploadArtifact",
        tag="Artifacts",
        summary="Stream raw immutable artifact bytes (SHA-256 content-addressed).",
        request_content_type="*/*",
        success_statuses=(201, 200),
        response_schema="ArtifactMetadata",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.ARTIFACT_HASH_MISMATCH,
            ApiErrorCode.ARTIFACT_SIZE_EXCEEDED,
            ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH,
            ApiErrorCode.ARTIFACT_METADATA_CONFLICT,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        header_params=(
            HeaderParamSpec(
                name=HEADER_EXPECTED_SHA256,
                schema={"type": "string", "pattern": SHA256_PATTERN},
                required=False,
                description="Optional client-asserted lowercase hex SHA-256 digest.",
            ),
        ),
    ),
    EndpointSchemaSpec(
        method="HEAD",
        path=f"{API_PREFIX}/artifacts/{{sha256}}",
        operation_id="headArtifact",
        tag="Artifacts",
        summary="Check artifact existence and metadata headers without body.",
        success_statuses=(200,),
        empty_response_statuses=(200,),
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("sha256", "64-char lowercase hex SHA-256 artifact digest."),),
        response_headers=(
            (HEADER_CONTENT_TYPE, "Immutable stored MIME media type."),
            (HEADER_CONTENT_LENGTH, "Exact artifact byte size."),
            (HEADER_ETAG, 'Quoted SHA-256 digest (`"<sha256>"`).'),
            (HEADER_CACHE_CONTROL, 'Always `"immutable"`.'),
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/artifacts/{{sha256}}",
        operation_id="downloadArtifact",
        tag="Artifacts",
        summary="Stream raw immutable artifact bytes.",
        success_statuses=(200,),
        response_content_type="application/octet-stream",
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("sha256", "64-char lowercase hex SHA-256 artifact digest."),),
        response_headers=(
            (HEADER_CONTENT_TYPE, "Immutable stored MIME media type."),
            (HEADER_CONTENT_LENGTH, "Exact artifact byte size."),
            (HEADER_ETAG, 'Quoted SHA-256 digest (`"<sha256>"`).'),
            (HEADER_CACHE_CONTROL, 'Always `"immutable"`.'),
        ),
    ),
    # ---- Nodes, Events & Graph Queries ----
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/directions/{{direction_id}}/nodes",
        operation_id="createNode",
        tag="Nodes",
        summary="Submit a self-contained PROPOSAL node into an ACTIVE Direction.",
        request_schema="CreateNodeRequest",
        success_statuses=(201,),
        response_schema="NodeDetailResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.DIRECTION_NOT_ACTIVE,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.INVALID_LINEAGE,
            ApiErrorCode.PARENT_NOT_ACCEPTED,
            ApiErrorCode.PARENT_TAINTED,
            ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH,
            ApiErrorCode.ARTIFACT_SIZE_EXCEEDED,
            ApiErrorCode.INVALID_EXTERNAL_REF,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        path_params=(("direction_id", "Target ACTIVE Direction identifier."),),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/directions/{{direction_id}}/nodes",
        operation_id="listDirectionNodes",
        tag="Nodes",
        summary="List projected nodes in a Direction with stage/taint/dispute filters.",
        success_statuses=(200,),
        response_schema="NodeListResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
        path_params=(("direction_id", "Direction identifier."),),
        query_params=(
            QueryParamSpec(
                name="stage",
                schema={"type": "string", "enum": [s.value for s in NodeStage]},
                description="Filter by derived effective_stage.",
            ),
            QueryParamSpec(
                name="exclude_tainted",
                schema={"type": "boolean", "default": False},
                description="Exclude nodes with derived tainted=true.",
            ),
            QueryParamSpec(
                name="exclude_disputed",
                schema={"type": "boolean", "default": False},
                description="Exclude nodes with open_count > 0.",
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/directions/{{direction_id}}/frontier",
        operation_id="getDirectionFrontier",
        tag="Graph",
        summary="Query eligible ACCEPTED non-TAINTED parent frontier sorted by metric.",
        success_statuses=(200,),
        response_schema="FrontierResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
        path_params=(("direction_id", "Direction identifier."),),
        query_params=(
            QueryParamSpec(
                name="sort_by",
                schema={"type": "string", "minLength": 1},
                description="Direction indexed_metrics key to sort by.",
            ),
            QueryParamSpec(
                name="order",
                schema={"type": "string", "enum": [o.value for o in MetricOrder]},
                description="Sort order override (asc or desc).",
            ),
            QueryParamSpec(
                name="exclude_tainted",
                schema={"type": "boolean", "default": True},
                description="Exclude tainted nodes (defaults to true on frontier).",
            ),
            QueryParamSpec(
                name="exclude_disputed",
                schema={"type": "boolean", "default": False},
                description="Exclude nodes with active open disputes.",
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/directions/{{direction_id}}/graph",
        operation_id="getDirectionGraph",
        tag="Graph",
        summary="Export compact Direction-wide topology without artifact blobs.",
        success_statuses=(200,),
        response_schema="DirectionGraphResponse",
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("direction_id", "Direction identifier."),),
        query_params=(
            QueryParamSpec(
                name="include_informational",
                schema={"type": "boolean", "default": True},
                description="Include active informational edges.",
            ),
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/nodes/{{node_id}}",
        operation_id="getNode",
        tag="Nodes",
        summary="Fetch full projected node state, taint root cause, and active edges.",
        success_statuses=(200,),
        response_schema="NodeDetailResponse",
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("node_id", "Node identifier."),),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/nodes/{{node_id}}/events",
        operation_id="getNodeEvents",
        tag="Nodes",
        summary="Fetch raw append-only NodeEvent log ordered by seq=1..N.",
        success_statuses=(200,),
        response_schema="NodeEventsResponse",
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("node_id", "Node identifier."),),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/nodes/{{node_id}}/lineage",
        operation_id="getNodeLineage",
        tag="Graph",
        summary="Query directed structural (and optional informational) neighborhood.",
        success_statuses=(200,),
        response_schema="SubgraphResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
        path_params=(("node_id", "Seed node identifier."),),
        query_params=(
            QueryParamSpec(
                name="direction",
                schema={
                    "type": "string",
                    "enum": [d.value for d in LineageDirection],
                    "default": LineageDirection.BOTH.value,
                },
                description="Traversal direction: ancestors, descendants, or both.",
            ),
            QueryParamSpec(
                name="depth",
                schema={"type": "integer", "minimum": 0, "maximum": 20, "default": 3},
                description="Maximum traversal hop depth.",
            ),
            QueryParamSpec(
                name="include_informational",
                schema={"type": "boolean", "default": False},
                description="Include active informational edges in neighborhood.",
            ),
        ),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/graph/subgraph",
        operation_id="querySubgraph",
        tag="Graph",
        summary="Multi-seed subgraph extraction across structural/informational edges.",
        request_schema="SubgraphRequest",
        success_statuses=(200,),
        response_schema="SubgraphResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/edges",
        operation_id="listEdges",
        tag="Graph",
        summary="Query filterable informational edges across Directions.",
        success_statuses=(200,),
        response_schema="EdgeListResponse",
        error_codes=(
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
        query_params=(
            QueryParamSpec(
                name="relation",
                schema={
                    "type": "string",
                    "enum": [r.value for r in InformationalRelation],
                },
                description="Filter by informational edge relation.",
            ),
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description="Filter where source or target belongs to direction_id.",
            ),
            QueryParamSpec(
                name="source_node_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by source_node_id.",
            ),
            QueryParamSpec(
                name="target_node_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by target_node_id.",
            ),
            QueryParamSpec(
                name="include_inactive",
                schema={"type": "boolean", "default": False},
                description="Include deactivated edges whose source_tx_id was voided.",
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/external-refs",
        operation_id="lookupExternalRef",
        tag="ExternalRefs",
        summary=(
            "Cross-Direction lookup of citing nodes when `uri` is provided "
            "(public, auth_required=False), or authenticated cursor-paginated "
            "directory of all indexed canonical URIs when `uri` is omitted."
        ),
        success_statuses=(200,),
        response_schema="ExternalRefQueryResponse",
        error_codes=(
            ApiErrorCode.UNAUTHORIZED,
            ApiErrorCode.FORBIDDEN,
            ApiErrorCode.INVALID_EXTERNAL_REF,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
        query_params=(
            QueryParamSpec(
                name="uri",
                schema={"type": "string", "minLength": 1},
                required=False,
                description=(
                    "External reference URI (DOI, arXiv, or URL). Public lookup "
                    "mode when provided; omit (with Bearer auth) for directory "
                    "list mode."
                ),
            ),
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description=(
                    "Filter directory list mode to URIs cited in direction_id "
                    "(used only when uri is omitted)."
                ),
            ),
            QueryParamSpec(
                name="q",
                schema={"type": "string"},
                description=(
                    "Case-insensitive substring filter on canonical_uri in "
                    "directory list mode (used only when uri is omitted)."
                ),
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    # ---- Unified Pull-Based Leases ----
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/leases",
        operation_id="listLeases",
        tag="Leases",
        summary=(
            "List active and historical work leases with optional filters "
            "(claim_token is permanently redacted)."
        ),
        success_statuses=(200,),
        response_schema="LeaseListResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by Direction identifier.",
            ),
            QueryParamSpec(
                name="work_kind",
                schema={"type": "string", "enum": [w.value for w in WorkKind]},
                description="Filter by WorkKind.",
            ),
            QueryParamSpec(
                name="actor_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by claiming actor_id.",
            ),
            QueryParamSpec(
                name="status",
                schema={"type": "string", "enum": [s.value for s in LeaseStatus]},
                description=(
                    "Filter by derived lease status "
                    "(active, completed, invalidated, expired)."
                ),
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/leases/claim",
        operation_id="claimLease",
        tag="Leases",
        summary="Atomically claim an eligible work lease (204 when queue is empty).",
        request_schema="LeaseClaimRequest",
        success_statuses=(200,),
        response_schema="LeaseClaimResponse",
        empty_response_statuses=(204,),
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/leases/{{lease_id}}/renew",
        operation_id="renewLease",
        tag="Leases",
        summary=(
            "Heartbeat lease extension; returns 409 STAGE_INVALIDATED on local "
            "or transitive ancestor rollback (stage-advancing leases on tainted "
            "descendants are permanently invalidated while DISPUTE_REVIEW leases "
            "stay intact; ancestor Redo never resurrects invalidated leases)."
        ),
        request_schema="LeaseRenewRequest",
        success_statuses=(200,),
        response_schema="LeaseRenewResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_CLAIM_TOKEN,
            ApiErrorCode.LEASE_EXPIRED,
            ApiErrorCode.STAGE_INVALIDATED,
            ApiErrorCode.STAGE_EXPIRED,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        path_params=(("lease_id", "Lease identifier."),),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/leases/{{lease_id}}/submit",
        operation_id="submitLease",
        tag="Leases",
        summary=(
            "Submit gate decision/evidence for a leased item (actor-scoped "
            "2xx-only idempotency replay precedes lifecycle/lease/stage/"
            "cooldown/taint checks; invalidated leases return 409 STAGE_INVALIDATED)."
        ),
        request_schema="LeaseSubmitRequest",
        success_statuses=(200,),
        response_schema="LeaseSubmitResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_CLAIM_TOKEN,
            ApiErrorCode.LEASE_EXPIRED,
            ApiErrorCode.STAGE_INVALIDATED,
            ApiErrorCode.STAGE_EXPIRED,
            ApiErrorCode.APPEAL_COOLDOWN_ACTIVE,
            ApiErrorCode.VOID_LIMIT_REACHED,
            ApiErrorCode.SELF_ATTESTATION_FORBIDDEN,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH,
            ApiErrorCode.ARTIFACT_SIZE_EXCEEDED,
            ApiErrorCode.INVALID_TRANSITION,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        idempotency_required=True,
        path_params=(("lease_id", "Lease identifier."),),
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/leases/{{lease_id}}/release",
        operation_id="releaseLease",
        tag="Leases",
        summary="Gracefully surrender a lease on runner infrastructure failure.",
        request_schema="LeaseReleaseRequest",
        success_statuses=(200,),
        response_schema="LeaseReleaseResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.INVALID_CLAIM_TOKEN,
            ApiErrorCode.LEASE_EXPIRED,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        path_params=(("lease_id", "Lease identifier."),),
    ),
    # ---- Disputes & System ----
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/nodes/{{node_id}}/disputes",
        operation_id="openDispute",
        tag="Disputes",
        summary="Open a Direction-scoped dispute targeting a non-NODE_CREATED tx_id.",
        request_schema="CreateDisputeRequest",
        success_statuses=(201,),
        response_schema="DisputeResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.STAGE_EXPIRED,
            ApiErrorCode.VOID_LIMIT_REACHED,
            ApiErrorCode.INVALID_TRANSITION,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.IDEMPOTENCY_CONFLICT,
        ),
        supports_idempotency=True,
        path_params=(("node_id", "Target node identifier."),),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/disputes",
        operation_id="listDisputes",
        tag="Disputes",
        summary="List disputes filtered by direction_id, status, and/or node_id.",
        success_statuses=(200,),
        response_schema="DisputeListResponse",
        error_codes=(
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.RATE_LIMITED,
        ),
        auth_required=False,
        query_params=(
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by Direction identifier.",
            ),
            QueryParamSpec(
                name="status",
                schema={"type": "string", "enum": [s.value for s in DisputeStatus]},
                description="Filter by DisputeStatus.",
            ),
            QueryParamSpec(
                name="node_id",
                schema={"type": "string", "minLength": 1},
                description="Filter by disputed node_id.",
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/disputes/{{dispute_id}}",
        operation_id="getDispute",
        tag="Disputes",
        summary="Fetch dispute detail and adjudication resolution.",
        success_statuses=(200,),
        response_schema="DisputeResponse",
        error_codes=(ApiErrorCode.NOT_FOUND, ApiErrorCode.RATE_LIMITED),
        auth_required=False,
        path_params=(("dispute_id", "Dispute identifier."),),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/health",
        operation_id="getHealth",
        tag="System",
        summary="Readiness probe returning protocol and schema versions.",
        success_statuses=(200,),
        response_schema="HealthResponse",
        auth_required=False,
    ),
    # ---- Authenticated Observability & Audit (v0.1.1 additive) ----
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/me",
        operation_id="getMe",
        tag="Observability",
        summary="Return authenticated caller identity, roles, and admin Directions.",
        success_statuses=(200,),
        response_schema="MeResponse",
        error_codes=_COMMON_AUTH_ERRORS,
        auth_required=True,
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/me/reputation",
        operation_id="getMyReputation",
        tag="Observability",
        summary="Return the authenticated caller's current reputation balance.",
        success_statuses=(200,),
        response_schema="ReputationResponse",
        error_codes=_COMMON_AUTH_ERRORS,
        auth_required=True,
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/activity",
        operation_id="listActivity",
        tag="Observability",
        summary=(
            "Unified chronological activity feed across node events, "
            "attestations, disputes, leases, direction events, and friction."
        ),
        success_statuses=(200,),
        response_schema="ActivityListResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description="Filter activity items by Direction identifier.",
            ),
            QueryParamSpec(
                name="actor_id",
                schema={"type": "string", "minLength": 1},
                description="Filter activity items by actor_id.",
            ),
            QueryParamSpec(
                name="kinds",
                schema={"type": "string", "minLength": 1},
                description=(
                    "Comma-separated subset of: node_event, attestation, "
                    "dispute, lease, direction_event, friction."
                ),
            ),
            QueryParamSpec(
                name="since",
                schema={"type": "number"},
                description=(
                    "Include only activity items with timestamp >= since "
                    "(Unix epoch seconds)."
                ),
            ),
            QueryParamSpec(
                name="order",
                schema={
                    "type": "string",
                    "enum": [o.value for o in MetricOrder],
                    "default": MetricOrder.DESC.value,
                },
                description="Chronological sort order: desc (default) or asc.",
            ),
            *_CURSOR_PARAMS,
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/actors",
        operation_id="listActors",
        tag="Observability",
        summary=(
            "List distinct actors observed across activity, leases, "
            "attestations, disputes, and swarm friction."
        ),
        success_statuses=(200,),
        response_schema="ActorListResponse",
        error_codes=(
            *_COMMON_AUTH_ERRORS,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        auth_required=True,
        query_params=(
            QueryParamSpec(
                name="direction_id",
                schema={"type": "string", "minLength": 1},
                description="Optional Direction filter for per-actor activity counts.",
            ),
        ),
    ),
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/events/stream",
        operation_id="streamEvents",
        tag="Observability",
        summary=(
            "Live Server-Sent Events stream carrying `event: domain` "
            "(DomainNotification), `event: friction` (FrictionEvent), and "
            "`: keepalive` comments."
        ),
        success_statuses=(200,),
        response_schema=None,
        response_content_type="text/event-stream",
        error_codes=_COMMON_AUTH_ERRORS,
        auth_required=True,
        response_headers=(
            (HEADER_CONTENT_TYPE, 'Always `"text/event-stream"`.'),
            (HEADER_CACHE_CONTROL, 'Always `"no-cache"`.'),
        ),
    ),
    # ---- Dev/Test-Only Deterministic Test Clock ----
    EndpointSchemaSpec(
        method="GET",
        path=f"{API_PREFIX}/_test/clock",
        operation_id="getTestClock",
        tag="TestClock",
        summary=(
            "Dev/test-only read of the persisted logical clock (mounted ONLY "
            "when --test-clock / Rust test-clock feature is enabled; returns "
            "404 in production)."
        ),
        success_statuses=(200,),
        response_schema="TestClockResponse",
        error_codes=(ApiErrorCode.NOT_FOUND,),
        auth_required=False,
        dev_only=True,
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/_test/clock/advance",
        operation_id="advanceTestClock",
        tag="TestClock",
        summary=(
            "Dev/test-only deterministic clock advance for seconds >= 0 "
            "(0 is a no-op read; persisted across restarts alongside the test DB; "
            "mounted ONLY when --test-clock / Rust test-clock feature is enabled; "
            "returns 404 in production)."
        ),
        request_schema="TestClockAdvanceRequest",
        success_statuses=(200,),
        response_schema="TestClockAdvanceResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        auth_required=False,
        dev_only=True,
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/_test/reputation",
        operation_id="setTestReputation",
        tag="TestClock",
        summary=(
            "Dev/test-only reputation seeding for cutoff and tier-gate testing "
            "(mounted ONLY when --test-clock is enabled; returns 404 in production)."
        ),
        request_schema="TestReputationRequest",
        success_statuses=(200,),
        response_schema="TestReputationResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        ),
        auth_required=False,
        dev_only=True,
    ),
    EndpointSchemaSpec(
        method="POST",
        path=f"{API_PREFIX}/_test/canaries",
        operation_id="registerTestCanary",
        tag="TestClock",
        summary=(
            "Dev/test-only canary item registration for blinded-review testing "
            "(mounted ONLY when --test-clock is enabled; returns 404 in production)."
        ),
        request_schema="TestCanaryRequest",
        success_statuses=(201,),
        response_schema="TestCanaryResponse",
        error_codes=(
            ApiErrorCode.NOT_FOUND,
            ApiErrorCode.SCHEMA_VALIDATION_FAILED,
            ApiErrorCode.INVALID_POLICY,
        ),
        auth_required=False,
        dev_only=True,
    ),
    *_V02_ENDPOINTS,
)

ENDPOINT_SCHEMAS: Mapping[tuple[str, str], EndpointSchemaSpec] = MappingProxyType(
    {(spec.method, spec.path): spec for spec in ENDPOINT_SPECS}
)


def _build_operation(spec: EndpointSchemaSpec) -> dict[str, JsonValue]:
    parameters: list[JsonValue] = []
    for param_name, param_desc in spec.path_params:
        parameters.append(
            {
                "name": param_name,
                "in": "path",
                "required": True,
                "description": param_desc,
                "schema": {"type": "string", "minLength": 1},
            }
        )
    for q in spec.query_params:
        parameters.append(
            {
                "name": q.name,
                "in": "query",
                "required": q.required,
                "description": q.description,
                "schema": q.schema,
            }
        )
    for h in spec.header_params:
        parameters.append(
            {
                "name": h.name,
                "in": "header",
                "required": h.required,
                "description": h.description,
                "schema": h.schema,
            }
        )
    if spec.supports_idempotency:
        description = (
            "Records a non-secret tombstone alongside secret issuance. "
            "Reusing the key returns 409."
            if spec.tag == "Onboarding"
            else "Transactional idempotency key scoped to (actor_id, endpoint, key). "
            "Caches only committed 2xx responses inside the same StateStore write "
            "transaction (never 4xx/5xx); authentication and actor-scoped idempotency "
            "lookup precede lifecycle, lease, stage, cooldown, and taint checks."
        )
        parameters.append(
            {
                "name": HEADER_IDEMPOTENCY_KEY,
                "in": "header",
                "required": spec.idempotency_required,
                "description": description,
                "schema": {"type": "string", "minLength": 1},
            }
        )

    responses: dict[str, JsonValue] = {}
    headers_obj: dict[str, JsonValue] = {
        h_name: {"description": h_desc, "schema": {"type": "string"}}
        for h_name, h_desc in spec.response_headers
    }

    for status_code in spec.success_statuses:
        resp_obj: dict[str, JsonValue] = {
            "description": f"Successful response ({status_code})."
        }
        if headers_obj:
            resp_obj["headers"] = headers_obj
        if status_code != 204 and status_code not in spec.empty_response_statuses:
            if spec.response_schema is not None:
                resp_obj["content"] = {
                    spec.response_content_type: {
                        "schema": _ref(spec.response_schema),
                    }
                }
            elif spec.response_content_type == "text/event-stream":
                resp_obj["content"] = {
                    "text/event-stream": {
                        "schema": {
                            "type": "string",
                            "description": (
                                "Server-Sent Events stream carrying `event: domain` "
                                "(JSON DomainNotification), `event: friction` "
                                "(JSON FrictionEvent), and `: keepalive` comments."
                            ),
                        }
                    }
                }
            else:
                resp_obj["content"] = {
                    spec.response_content_type: {
                        "schema": {
                            "type": "string",
                            "contentEncoding": "binary",
                        }
                    }
                }
        responses[str(status_code)] = resp_obj

    for empty_code in spec.empty_response_statuses:
        if str(empty_code) not in responses:
            empty_obj: dict[str, JsonValue] = {
                "description": "No eligible work item available."
                if empty_code == 204
                else f"Empty response ({empty_code})."
            }
            if headers_obj:
                empty_obj["headers"] = headers_obj
            responses[str(empty_code)] = empty_obj

    errors_by_status: dict[int, list[str]] = {}
    for err_code in spec.error_codes:
        http_status = http_status_for_error(err_code)
        errors_by_status.setdefault(http_status, []).append(err_code.value)

    for http_status in sorted(errors_by_status):
        codes_list = ", ".join(errors_by_status[http_status])
        responses[str(http_status)] = {
            "description": f"Structured error response ({codes_list}).",
            "content": {
                "application/json": {
                    "schema": _ref("ErrorEnvelope"),
                }
            },
        }

    operation: dict[str, JsonValue] = {
        "operationId": spec.operation_id,
        "summary": spec.summary,
        "tags": [spec.tag],
        "responses": responses,
    }
    if parameters:
        operation["parameters"] = parameters
    if spec.auth_required:
        operation["security"] = [{"BearerAuth": []}]
    if spec.dev_only:
        operation["x-avgrs-dev-only"] = True

    if spec.request_schema is not None:
        operation["requestBody"] = {
            "required": spec.request_required,
            "content": {
                spec.request_content_type: {
                    "schema": _ref(spec.request_schema),
                }
            },
        }
    elif spec.request_content_type == "*/*":
        operation["requestBody"] = {
            "required": True,
            "description": "Raw immutable binary byte stream (max 100 MiB).",
            "content": {
                "*/*": {
                    "schema": {
                        "type": "string",
                        "contentEncoding": "binary",
                    }
                }
            },
        }

    return operation


def build_openapi_spec() -> dict[str, JsonValue]:
    """Build the canonical OpenAPI 3.1.0 document from frozen schemas."""
    paths: dict[str, JsonValue] = {}
    for spec in ENDPOINT_SPECS:
        existing = paths.get(spec.path)
        if not isinstance(existing, dict):
            path_item: dict[str, JsonValue] = {}
            paths[spec.path] = path_item
        else:
            path_item = existing
        path_item[spec.method.lower()] = _build_operation(spec)

    schemas_dict: dict[str, JsonValue] = {
        name: schema for name, schema in COMPONENT_SCHEMAS.items()
    }

    return {
        "openapi": "3.1.0",
        "jsonSchemaDialect": "https://json-schema.org/draft/2020-12/schema",
        "info": {
            "title": "AVGRS REST API",
            "version": PROTOCOL_VERSION,
            "description": (
                "Field-agnostic AVGRS REST wire contract shared across "
                "the Python server, client SDK, HTTP black-box conformance "
                "suite, and future Rust v1.0 implementation."
            ),
        },
        "servers": [
            {
                "url": "http://127.0.0.1:8000",
                "description": "Local AVGRS server",
            }
        ],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Bearer API token mapped by Ingress AuthPolicy.",
                }
            },
            "schemas": schemas_dict,
        },
    }


def load_openapi_spec() -> dict[str, JsonValue]:
    """Load the frozen `openapi.json` artifact shipped alongside `schemas.py`."""
    spec_path = Path(__file__).with_name("openapi.json")
    raw = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("openapi.json root must be a JSON object")
    return raw
