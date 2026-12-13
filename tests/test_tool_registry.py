"""AVGRS exposes the same scoped evidence tools across all three transports."""

from types import SimpleNamespace

import pytest

from avgrs_workspace.tools import agy_mcp, api_chat, tool_registry


@pytest.mark.parametrize(
    "role, names",
    [
        (
            "researcher",
            [
                "search_experiments",
                "get_literature_context",
                "search_external_literature",
                "fetch_html_pages",
                "read_tool_page",
            ],
        ),
        ("worker", ["fetch_html_pages", "read_tool_page"]),
        ("verifier", ["read_review_source", "read_tool_page"]),
        ("synthesizer", []),
    ],
)
def test_transport_schemas_and_role_permissions(role, names):
    flags = {name: role == name for name in ("researcher", "worker", "verifier")}
    dynamic = tool_registry.role_tools(**flags)
    assert [tool["name"] for tool in dynamic] == names
    assert agy_mcp.role_tools(role) == dynamic
    callbacks = SimpleNamespace(lit_context=True, external_search=True, fetch_html=True)
    functions = api_chat.ApiChat._tools_for_role(callbacks, **flags)
    assert [entry["function"] for entry in functions] == [
        {"name": tool["name"], "description": tool["description"], "parameters": tool["inputSchema"]}
        for tool in dynamic
    ]


def test_scoped_tools_cannot_be_invoked_as_workspace_commands():
    for name in ("read_review_source", "read_tool_page", "unrecognized"):
        with pytest.raises(ValueError):
            tool_registry.helper_command(name, {})
