"""Contracts for the isolated private beta deployment."""

import re
from pathlib import Path
from typing import cast

import yaml

from avgrs.protocol.schemas import ENDPOINT_SPECS

BETA = Path(__file__).resolve().parents[2] / "deploy/beta"


def _compose(name: str, key: str) -> dict[str, dict[str, object]]:
    document = cast(
        dict[str, dict[str, dict[str, object]]],
        yaml.safe_load((BETA / name).read_text()),
    )
    return document[key]


def test_preview_bindings_and_api_sandbox() -> None:
    services = _compose("compose.yaml", "services")
    assert set(services) == {"api", "proxy"}
    proxy = services["proxy"]
    api = services["api"]
    assert proxy["ports"] == ["127.0.0.1:8100:8100", "127.0.0.1:8101:8101"]
    assert "ports" not in api
    assert (api["cpus"], api["mem_limit"], api["pids_limit"]) == (2, "2g", 128)
    assert api["tmpfs"] == ["/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777"]
    for service in (api, proxy):
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in service["security_opt"]
    assert api["networks"] == ["preview-api"]
    assert _compose("compose.yaml", "networks")["preview-api"]["internal"] is True


def test_external_connector_has_no_path_to_preview_network() -> None:
    services = _compose("compose.ingress.yaml", "services")
    tunnel = services["cloudflared"]
    ingress = services["ingress"]
    api = services["api"]
    assert set(tunnel["networks"]) == {"tunnel", "egress"}
    assert set(ingress["networks"]) == {"tunnel", "ingress-api"}
    assert set(api["networks"]) == {"ingress-api"}
    assert "ports" not in ingress and "ports" not in tunnel
    assert _compose("compose.ingress.yaml", "networks")["tunnel"]["internal"] is True


def test_agent_allowlist_covers_research_only() -> None:
    agent_routes = (BETA / "routes.caddy").read_text().split("(agent) {", 1)[1]
    matchers = re.findall(r"method ([A-Z ]+)\n\s*path_regexp (\S+)", agent_routes)
    assert matchers
    for endpoint in ENDPOINT_SPECS:
        parts = endpoint.path.split("/")[3:]
        blocked = (
            parts[0] in {"_test", "admin", "auth", "invites"}
            or parts[:2] == ["me", "tokens"]
            or parts[-1] in {"approve", "deny", "archive", "config"}
            or (parts == ["directions"] and endpoint.method == "POST")
        )
        path = re.sub(r"\{sha256\}", "0" * 64, endpoint.path)
        path = re.sub(r"\{\w+\}", "example-id", path)
        allowed = any(
            endpoint.method in methods.split() and re.fullmatch(pattern, path)
            for methods, pattern in matchers
        )
        assert allowed != blocked, (endpoint.method, endpoint.path)
