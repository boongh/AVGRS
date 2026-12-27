"""Adapters between the frozen JSON protocol and service-layer records."""

from __future__ import annotations

import math
from dataclasses import asdict, is_dataclass
from functools import cache
from typing import TYPE_CHECKING

from avgrs.core.types import (
    ArtifactRef,
    InformationalEdge,
    InformationalRelation,
    LineageKind,
    MetricOrder,
    NodeStage,
    PinnedParent,
    StageAdvancedEvent,
    StageTTLs,
)
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import (
    COMPONENT_SCHEMAS,
    IMMUTABLE_DIRECTION_FIELDS,
    DirectionStatus,
    DisputeStatus,
    EndpointSchemaSpec,
    LeaseStatus,
    LineageDirection,
    RepinStatus,
    WorkKind,
)
from avgrs.service import (
    Actor,
    AvgrsService,
    ClaimLeaseResult,
    CursorPage,
    DirectionRecord,
    ExternalRefSummary,
    LeaseSummary,
    MeInfo,
    NodeView,
    OperationalConfigPatch,
    ServiceError,
)
from avgrs.service.redaction import redact_payload
from avgrs.service.visibility import reader

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator


def invalid(message: str) -> ServiceError:
    """Construct an API input error without leaking raw caller secrets."""
    return ServiceError(code=ApiErrorCode.SCHEMA_VALIDATION_FAILED, message=message)


@cache
def _validator(name: str) -> Draft202012Validator:
    from jsonschema import Draft202012Validator

    return Draft202012Validator(
        {
            "components": {"schemas": dict(COMPONENT_SCHEMAS)},
            "$ref": "#/components/schemas/" + name,
        }
    )


def _query(spec: EndpointSchemaSpec, raw: dict) -> dict:
    from jsonschema import Draft202012Validator

    status_enum = {
        "Directions": DirectionStatus,
        "Leases": LeaseStatus,
        "Re-pins": RepinStatus,
    }.get(spec.tag, DisputeStatus)
    enums = {
        "order": MetricOrder,
        "stage": NodeStage,
        "relation": InformationalRelation,
        "direction": LineageDirection,
        "work_kind": WorkKind,
        "status": status_enum,
    }
    result = {}
    for param in spec.query_params:
        key = param.name
        if key not in raw:
            if param.required:
                raise invalid(f"Missing {key}")
            continue
        value = raw[key]
        if isinstance(value, str):
            if param.schema["type"] == "boolean":
                value = {"true": True, "false": False}.get(value.lower())
            elif param.schema["type"] == "integer":
                try:
                    value = int(value)
                except ValueError as error:
                    raise invalid(f"Invalid {key}") from error
            elif param.schema["type"] == "number":
                try:
                    value = float(value)
                except ValueError as error:
                    raise invalid(f"Invalid {key}") from error
                if not math.isfinite(value):
                    raise invalid(f"Invalid {key}")
        elif isinstance(value, float) and not math.isfinite(value):
            raise invalid(f"Invalid {key}")
        if not Draft202012Validator(param.schema).is_valid(value):
            raise invalid(f"Invalid {key}")
        result[key] = enums[key](value) if key in enums else value
    return result


def _redact_signers(records: list[dict]) -> None:
    for record in records:
        record.pop("actor_id", None)
        record.pop("attestation_id", None)


def _node(view: NodeView, *, detail: bool, frontier: bool = False) -> dict:
    p = view.projected
    hide_partial = p.direction_id not in reader.get().admin_directions and not any(
        isinstance(e, StageAdvancedEvent) and e.to_stage == NodeStage.EVIDENCED
        for e in p.active_chain
    )
    node = dict(
        node_id=p.node_id,
        direction_id=p.direction_id,
        lineage_kind=p.lineage_kind,
        parents=[asdict(parent) for parent in p.parents],
        payload_hash=view.payload_hash,
        base_stage=p.base_stage,
        effective_stage=p.effective_stage,
        head_tx_id=p.head_tx_id,
        tainted=view.taint.tainted,
        disputes=asdict(view.disputes)
        if frontier
        else dict(
            open_count=view.disputes.open_count,
            contested_tx_ids=view.disputes.contested_tx_ids,
        ),
        active_lease_count=view.active_lease_count,
        max_concurrent_leases=view.max_concurrent_leases,
        stage_deadline=p.stage_deadline,
        cooldown_until=p.cooldown_until,
        metrics={} if hide_partial else view.metrics,
        summaries=view.summaries,
        created_by=view.created_by,
        created_at=view.created_at,
    )
    if p.effective_parents != p.parents:
        node["effective_parents"] = [asdict(parent) for parent in p.effective_parents]
    if detail:
        node.update(
            payload=view.payload,
            disputable_tx_ids=view.disputable_tx_ids,
            input_artifacts=[asdict(ref) for ref in view.input_artifacts],
            output_artifacts=[]
            if hide_partial
            else [asdict(ref) for ref in view.output_artifacts],
            evidence_attestations=[
                dict(
                    attestation_id=a.attestation_id,
                    actor_id=a.actor_id,
                    evidence_payload=a.payload["evidence_payload"],
                    output_artifacts=[asdict(ref) for ref in a.artifact_refs],
                    receipt=a.receipt,
                    submitted_at=a.submitted_at,
                    attempt_epoch=a.attempt_epoch,
                )
                for a in view.evidence_attestations
                if not hide_partial
            ],
            active_chain=[asdict(event) for event in p.active_chain],
            redo_stack=dict(
                depth=len(p.redo_stack),
                void_depth=p.void_depth,
                total_voids=p.total_voids,
                last_void_tx_id=p.last_void_tx_id,
                voided_tx_ids=[event.tx_id for event in p.redo_stack],
            ),
            taint_report=dict(
                tainted=view.taint.tainted,
                broken_pins=[
                    dict(node_id=n, **asdict(pin)) for n, pin in view.taint.broken_pins
                ],
            ),
            informational_edges=[asdict(e) for e in view.informational_edges],
            external_refs=view.external_refs,
        )
        if p.node_id in reader.get().owned_private:
            _redact_signers(node["active_chain"])
            _redact_signers(node["evidence_attestations"])
    return node


def _record(result: object, *, detail: bool = True) -> object:
    if isinstance(result, NodeView):
        return _node(result, detail=detail)
    if isinstance(result, DirectionRecord):
        data = asdict(result)
        data.update(data.pop("config"))
        aggregations = data.pop("indexed_metric_aggregations")
        data["indexed_metrics"] = {
            m.name: dict(
                pointer=m.pointer,
                order=m.order,
                aggregation=aggregations.get(m.name, "median"),
            )
            for m in result.indexed_metrics
        }
        return data
    if isinstance(result, MeInfo):
        return dict(
            actor_id=result.actor_id,
            roles=list(result.roles),
            admin_direction_ids=list(result.admin_direction_ids),
        )
    if isinstance(result, ExternalRefSummary):
        return dict(
            canonical_uri=result.canonical_uri,
            node_count=result.node_count,
            direction_ids=list(result.direction_ids),
        )
    if isinstance(result, LeaseSummary):
        # Security invariant: claim_token is NEVER serialized in read responses.
        return dict(
            lease_id=result.lease_id,
            work_kind=result.work_kind,
            direction_id=result.direction_id,
            node_id=result.node_id,
            dispute_id=result.dispute_id,
            pinned_tx_id=result.pinned_tx_id,
            actor_id=result.actor_id,
            worker_id=result.worker_id,
            claimed_at=result.claimed_at,
            lease_until=result.lease_until,
            stage_deadline=result.stage_deadline,
            invalidated_at=result.invalidated_at,
            completed=result.completed,
            status=result.status,
        )
    if isinstance(result, CursorPage):
        return dict(
            items=[_record(item, detail=False) for item in result.items],
            next_cursor=result.next_cursor,
        )
    if isinstance(result, ClaimLeaseResult):
        lease = result.lease
        node = _node(result.node, detail=True)
        artifacts = node["input_artifacts"] + node["output_artifacts"]
        if result.dispute:
            artifacts.extend(asdict(ref) for ref in result.dispute.evidence_artifacts)
        if lease.opaque_work_id is not None:
            evidence = node["evidence_attestations"]
            node = {
                key: node[key]
                for key in (
                    "direction_id",
                    "payload",
                    "input_artifacts",
                    "output_artifacts",
                    "metrics",
                    "disputes",
                    "stage_deadline",
                )
            }
            node["node_id"] = lease.opaque_work_id
            node["evidence_attestations"] = [
                {
                    key: att[key]
                    for key in ("evidence_payload", "output_artifacts", "receipt")
                }
                for att in evidence
            ]
        response = dict(
            lease_id=lease.lease_id,
            claim_token=lease.claim_token,
            work_kind=lease.work_kind,
            direction_id=lease.direction_id,
            node_id=lease.opaque_work_id or lease.node_id,
            dispute_id=lease.dispute_id,
            pinned_tx_id=lease.opaque_work_id or lease.pinned_tx_id,
            lease_until=lease.lease_until,
            node=node,
            artifacts=artifacts,
            disputes=node["disputes"],
            dispute=_record(result.dispute),
        )
        if lease.opaque_work_id is not None:
            response.update(
                opaque_work_id=lease.opaque_work_id, payload=node["payload"]
            )
        if result.repin is not None:
            response["repin"] = _record(result.repin)
        return response
    return asdict(result) if is_dataclass(result) else result


# The protocol uses descriptive operation IDs, distinct from service method names.
_METHODS = {
    "createDirection": "create_direction",
    "listDirections": "list_directions",
    "getDirection": "get_direction",
    "approveDirection": "approve_direction",
    "denyDirection": "deny_direction",
    "archiveDirection": "archive_direction",
    "updateDirectionConfig": "patch_direction_config",
    "createNode": "create_node",
    "listDirectionNodes": "list_nodes",
    "getDirectionFrontier": "get_frontier",
    "getDirectionGraph": "get_direction_graph",
    "getNode": "get_node",
    "getNodeEvents": "get_node_events",
    "getNodeLineage": "get_node_lineage",
    "querySubgraph": "extract_subgraph",
    "listEdges": "list_edges",
    "lookupExternalRef": "find_external_refs",
    "listLeases": "list_leases",
    "checkinWorker": "checkin_worker",
    "getHand": "get_hand",
    "listOpenWork": "list_open_work",
    "claimLease": "claim_lease",
    "renewLease": "renew_lease",
    "submitLease": "submit_lease",
    "releaseLease": "release_lease",
    "openDispute": "open_dispute",
    "listDisputes": "list_disputes",
    "getDispute": "get_dispute",
    "getMe": "get_me",
    "getMyReputation": "get_my_reputation",
    "createInvite": "create_invite",
    "mintToken": "mint_token",
    "listTokens": "list_tokens",
    "revokeToken": "revoke_token",
    "requestRepin": "request_repin",
    "listRepins": "list_repins",
    "listAllRepins": "list_repins_global",
    "listActivity": "list_activity",
    "listActors": "list_actors",
    "adminGetReputation": "admin_get_reputation",
    "adminListRepLedger": "admin_list_rep_ledger",
    "adminListRepPairs": "admin_list_rep_pairs",
    "adminGetCanariesSummary": "admin_get_canaries_summary",
    "adminGetScheduler": "admin_get_scheduler",
    "adminOverview": "admin_overview",
    "adminListUserTokens": "admin_list_user_tokens",
    "adminRevokeUserToken": "admin_revoke_user_token",
    "adminRevokeInvite": "admin_revoke_invite",
    "adminListUsers": "admin_list_users",
    "adminDisableUser": "admin_disable_user",
    "adminListInvites": "admin_list_invites",
}


def _edges(values: list[dict]) -> tuple[InformationalEdge, ...]:
    # Source IDs are allocated by the transaction that commits these edges.
    return tuple(
        InformationalEdge(
            source_node_id="",
            source_tx_id="",
            target_node_id=v["target_node_id"],
            target_tx_id=v.get("target_tx_id"),
            relation=InformationalRelation(v["relation"]),
        )
        for v in values
    )


def dispatch(
    service: AvgrsService,
    spec: EndpointSchemaSpec,
    actor: Actor,
    path: dict,
    query: dict,
    body: dict,
    key: str | None,
    *,
    client_id: str = "local",
) -> object:
    # Worker previews use claim eligibility and redaction, even when the
    # underlying node is hidden from graph reads. Issuing a hand writes tickets.
    if spec.operation_id in {"getHand", "listOpenWork"}:
        return _dispatch(
            service, spec, actor, path, query, body, key, client_id=client_id
        )
    if spec.method == "GET" or spec.operation_id == "querySubgraph":
        # A keyed subgraph read persists its fingerprint in the outer transaction.
        keyed_read = spec.operation_id == "querySubgraph" and bool(key)
        with service.read_visibility(actor, write=keyed_read) as access:
            if path.get("node_id") in access.hidden:
                raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Unknown node")
            result = _dispatch(
                service, spec, actor, path, query, body, key, client_id=client_id
            )
            if (
                spec.operation_id == "getNodeEvents"
                and path["node_id"] in access.owned_private
            ):
                _redact_signers(result["events"])
            if spec.operation_id in ("getDispute", "listDisputes"):
                for dispute in result.get("items", [result]):
                    if dispute["node_id"] in access.hidden:
                        raise ServiceError(
                            code=ApiErrorCode.NOT_FOUND, message="Unknown dispute"
                        )
                    if dispute["dispute_id"] in access.private_disputes:
                        dispute.pop("opened_by", None)
            return result
    return _dispatch(service, spec, actor, path, query, body, key, client_id=client_id)


def _dispatch(
    service: AvgrsService,
    spec: EndpointSchemaSpec,
    actor: Actor,
    path: dict,
    query: dict,
    body: dict,
    key: str | None,
    *,
    client_id: str = "local",
) -> object:
    """Validate the same transport input and call the same facade for REST and MCP."""
    op = spec.operation_id
    if spec.idempotency_required and not (key and key.strip()):
        raise invalid("Idempotency-Key is required")
    if op == "updateDirectionConfig" and IMMUTABLE_DIRECTION_FIELDS.intersection(body):
        raise ServiceError(
            code=ApiErrorCode.IMMUTABLE_FIELD, message="Immutable Direction field"
        )
    if spec.request_schema:
        error = next(_validator(spec.request_schema).iter_errors(body), None)
        if error:
            location = ".".join(map(str, error.absolute_path)) or spec.request_schema
            raise invalid(f"Invalid {location} ({error.validator})")
    if op == "getHealth":
        return _record(service.health())
    if op == "getTestClock":
        return _record(service.get_test_clock())
    if op == "advanceTestClock":
        return _record(
            service.advance_test_clock(
                body["seconds"],
                actor=actor if actor.is_authenticated else None,
                idempotency_key=key,
            )
        )
    if op == "setTestReputation":
        return _record(service.set_test_reputation(**body))
    if op == "registerTestCanary":
        return _record(service.register_test_canary(**body))

    if op == "acceptInvite":
        return service.accept_invite(**body, idempotency_key=key, client_id=client_id)
    if op == "registerUser":
        return service.register_user(**body, idempotency_key=key, client_id=client_id)
    kwargs = {**path, **_query(spec, query)}
    if op == "lookupExternalRef":
        if "uri" in kwargs:
            lookup_kwargs = {
                k: v for k, v in kwargs.items() if k in {"uri", "cursor", "limit"}
            }
            return _record(service.find_external_refs(actor, **lookup_kwargs))
        dir_kwargs = {
            k: v
            for k, v in kwargs.items()
            if k in {"direction_id", "q", "cursor", "limit"}
        }
        return _record(service.list_external_refs_directory(actor, **dir_kwargs))
    if spec.supports_idempotency or op in {
        "renewLease",
        "releaseLease",
        "querySubgraph",
    }:
        kwargs["idempotency_key"] = key
    if op == "createDirection":
        kwargs["payload"] = body
    elif op == "updateDirectionConfig":
        patch = body.copy()
        if "stage_ttls" in patch:
            patch["stage_ttls"] = StageTTLs(**patch["stage_ttls"])
        kwargs["patch"] = OperationalConfigPatch(**patch)
    elif op == "createNode":
        kwargs.update(
            lineage_kind=LineageKind(body["lineage_kind"]),
            parents=tuple(PinnedParent(**p) for p in body["parents"]),
            payload=body["payload"],
            input_artifacts=tuple(
                ArtifactRef(**r) for r in body.get("input_artifacts", [])
            ),
            informational_edges=_edges(body.get("informational_edges", [])),
            external_refs=tuple(body.get("external_refs", [])),
        )
    elif op == "claimLease":
        kwargs.update(body)
        kwargs["work_kind"] = WorkKind(body["work_kind"])
    elif op == "submitLease":
        payload = body.copy()
        kwargs.update(
            claim_token=payload.pop("claim_token"),
            artifact_refs=tuple(
                ArtifactRef(**r) for r in payload.pop("output_artifacts", [])
            ),
            informational_edges=_edges(payload.pop("informational_edges", [])),
            payload=payload.get("payload", payload),
        )
    elif op == "openDispute":
        kwargs.update(body)
        kwargs["evidence_artifacts"] = tuple(
            ArtifactRef(**r) for r in body.get("evidence_artifacts", [])
        )
    else:
        kwargs.update(body)
    result = getattr(service, _METHODS[op])(actor, **kwargs)
    if isinstance(result, ClaimLeaseResult):
        response = _record(result)
        lease = result.lease
        config = service.get_direction(actor, lease.direction_id).config
        node = response["node"]
        if lease.work_kind == WorkKind.EVIDENCE_RUN:
            if config.required_evidence_count >= 2:
                for field in (
                    "output_artifacts",
                    "metrics",
                    "evidence_attestations",
                    "summaries",
                ):
                    node.pop(field, None)
                response["artifacts"] = node["input_artifacts"]
            if config.blind_review_leases:
                response["node"] = node = {
                    k: node[k]
                    for k in (
                        "direction_id",
                        "payload",
                        "input_artifacts",
                        "stage_deadline",
                    )
                }
        if lease.opaque_work_id is not None or (
            lease.work_kind == WorkKind.EVIDENCE_RUN and config.blind_review_leases
        ):
            node["payload"] = redact_payload(
                node["payload"], config.blind_redacted_pointers
            )
        response["payload"] = node["payload"]
        response["scope_rubric"] = result.scope_rubric
        if (
            result.dispute
            and not actor.is_admin_for(lease.direction_id)
            and result.dispute.opened_by != actor.effective_actor_id
        ):
            response["dispute"].pop("opened_by", None)
        return response
    if op == "getDirectionFrontier":
        return dict(
            items=[_node(item, detail=False, frontier=True) for item in result.items],
            next_cursor=result.next_cursor,
        )
    if op == "listActors":
        return dict(items=[asdict(item) for item in result])
    if op == "getNodeEvents":
        return dict(
            node_id=result[0].node_id,
            direction_id=result[0].direction_id,
            events=[asdict(e) for e in result],
        )
    if op == "renewLease":
        return dict(
            lease_id=result.lease_id,
            lease_until=result.lease_until,
            pinned_tx_id=result.opaque_work_id or result.pinned_tx_id,
        )
    return _record(result)
