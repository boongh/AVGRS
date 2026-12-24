"""MCP maps missing path arguments to the canonical validation envelope."""

import json

import pytest

from avgrs.protocol.errors import ApiErrorCode, http_status_for_error

from ._swarm import VOTE


def rpc(s, actor, method, **params):
    response = s.client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {actor}",
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "method": method, "id": 1, "params": params},
    )
    assert response.status_code == 200
    assert "result" in response.json(), response.text
    assert "KeyError" not in response.text and "Traceback" not in response.text
    return response.json()["result"]


@pytest.mark.parametrize(
    "operation,param",
    [
        ("getNode", "node_id"),
        ("getDirectionGraph", "direction_id"),
        ("getDispute", "dispute_id"),
        ("renewLease", "lease_id"),
        ("submitLease", "lease_id"),
    ],
)
def test_missing_required_path_parameter(swarm, operation, param):
    s = swarm(mcp=True)
    tools = {t["name"]: t for t in rpc(s, "first", "tools/list")["tools"]}
    assert param in tools[operation]["inputSchema"]["required"]
    s.direction()
    nid = s.evidenced()
    values = {"node_id": nid, "direction_id": "lab"}
    args = {}
    if param == "dispute_id":
        values[param] = s.dispute(nid)[param]
    if param == "lease_id":
        lease = s.claim("first", VOTE)
        values[param] = lease[param]
        args["body"] = {"claim_token": lease["claim_token"]}
        if operation == "submitLease":
            args["idempotency_key"] = "test"
            args["body"].update(verdict="PASS", review_receipt={})

    result = rpc(s, "first", "tools/call", name=operation, arguments=args)
    assert result["isError"] is True
    envelope = result.get("structuredContent")
    assert envelope and envelope["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    assert http_status_for_error(ApiErrorCode(envelope["error"]["code"])) == 400
    assert json.loads(result["content"][0]["text"]) == envelope
    valid = rpc(
        s,
        "first",
        "tools/call",
        name=operation,
        arguments={**args, param: values[param]},
    )
    assert not valid["isError"], valid
