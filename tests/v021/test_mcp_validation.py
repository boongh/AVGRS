"""MCP maps missing path arguments to the canonical validation envelope."""

import json

import pytest

from avgrs.protocol.errors import ApiErrorCode, http_status_for_error


@pytest.mark.parametrize(
    "operation,args",
    [
        ("getNode", {}),
        ("getDirectionGraph", {}),
        ("getDispute", {}),
        ("renewLease", {"body": {"claim_token": "valid-shape"}}),
        (
            "submitLease",
            {
                "idempotency_key": "test",
                "body": {
                    "claim_token": "valid-shape",
                    "verdict": "PASS",
                    "review_receipt": {},
                },
            },
        ),
    ],
)
def test_missing_required_path_parameter(swarm, operation, args):
    s = swarm(mcp=True)
    response = s.client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer admin",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "method": "tools/call",
            "id": 1,
            "params": {"name": operation, "arguments": args},
        },
    )
    assert response.status_code == 200
    assert "result" in response.json(), response.text
    result = response.json()["result"]
    assert result["isError"] is True
    assert "KeyError" not in response.text and "Traceback" not in response.text
    envelope = result.get("structuredContent")
    assert envelope and envelope["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    assert http_status_for_error(ApiErrorCode(envelope["error"]["code"])) == 400
    assert json.loads(result["content"][0]["text"]) == envelope
