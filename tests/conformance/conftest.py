"""Pytest fixtures for the AVGRS HTTP-only black-box conformance suite.

CRITICAL INVARIANT: Never import anything from `src/avgrs` here.
All tests communicate strictly over HTTP with the target server configured via
`AVGRS_BASE_URL` (default `http://127.0.0.1:8000`).
"""

from __future__ import annotations

import http.client
import os
import subprocess
import time
from collections.abc import Callable

import pytest

from ._http import API_PREFIX, ApiClient, register_active_direction

DEFAULT_BASE_URL: str = "http://127.0.0.1:8000"


def _env_token(var_name: str, default: str) -> str:
    return os.environ.get(var_name, default)


@pytest.fixture(scope="session")
def server_health() -> dict[str, object]:
    """Verify target AVGRS server reachability via `GET /api/v1/health`."""
    raw_url = os.environ.get("AVGRS_BASE_URL", DEFAULT_BASE_URL).strip()
    if not raw_url:
        raw_url = DEFAULT_BASE_URL
    client = ApiClient(raw_url, token=None, timeout=5.0)
    try:
        resp = client.get(f"{API_PREFIX}/health", auth=False)
    except (OSError, http.client.HTTPException) as exc:
        pytest.fail(
            f"AVGRS conformance target server is unreachable at {raw_url!r} "
            f"({type(exc).__name__}: {exc}). Start an AVGRS server (with "
            "--test-clock enabled) and set AVGRS_BASE_URL before running "
            "tests/conformance/."
        )
    if resp.status != 200:
        pytest.fail(
            f"AVGRS server health check GET {raw_url}{API_PREFIX}/health returned "
            f"HTTP {resp.status}: {resp.text()}"
        )
    data = resp.json_dict()
    assert data.get("status") == "ok", f"Unexpected health payload: {data!r}"
    return data


@pytest.fixture(scope="session")
def base_url(server_health: dict[str, object]) -> str:
    """Return the verified base URL of the running AVGRS target server."""
    _ = server_health
    raw_url = os.environ.get("AVGRS_BASE_URL", DEFAULT_BASE_URL).strip()
    return (raw_url or DEFAULT_BASE_URL).rstrip("/")


@pytest.fixture(scope="session")
def anon_client(base_url: str) -> ApiClient:
    """Unauthenticated HTTP client (no Authorization header)."""
    return ApiClient(base_url, token=None)


@pytest.fixture(scope="session")
def invalid_token_client(base_url: str) -> ApiClient:
    """HTTP client configured with an invalid bearer token."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_INVALID_TOKEN", "avgrs-invalid-token"),
    )


@pytest.fixture(scope="session")
def admin_client(base_url: str) -> ApiClient:
    """Admin actor client (approves/denies/archives Directions, patches config)."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_ADMIN_TOKEN", "avgrs-admin-token"),
    )


@pytest.fixture(scope="session")
def proposer_client(base_url: str) -> ApiClient:
    """Proposer actor client (registers Directions, uploads artifacts, proposes)."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_PROPOSER_TOKEN", "avgrs-proposer-token"),
    )


@pytest.fixture(scope="session")
def auditor_client(base_url: str) -> ApiClient:
    """Semantic Auditor actor client (claims/submits `SEMANTIC_AUDIT`)."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_AUDITOR_TOKEN", "avgrs-auditor-token"),
    )


@pytest.fixture(scope="session")
def evidencer_client(base_url: str) -> ApiClient:
    """Primary Evidence Runner actor client (claims/submits `EVIDENCE_RUN`)."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_EVIDENCER_TOKEN", "avgrs-evidencer-1-token"),
    )


@pytest.fixture(scope="session")
def evidencer2_client(base_url: str) -> ApiClient:
    """Second distinct Evidence Runner actor for multi-evidencer (`k > 1`) tests."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_EVIDENCER2_TOKEN", "avgrs-evidencer-2-token"),
    )


@pytest.fixture(scope="session")
def evidencer3_client(base_url: str) -> ApiClient:
    """Third distinct Evidence Runner actor for concurrency cap tests."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_EVIDENCER3_TOKEN", "avgrs-evidencer-3-token"),
    )


@pytest.fixture(scope="session")
def reviewer_client(base_url: str) -> ApiClient:
    """Independent Acceptance Reviewer actor (`actor_id != evidencer`)."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_REVIEWER_TOKEN", "avgrs-reviewer-token"),
    )


@pytest.fixture(scope="session")
def arbiter_client(base_url: str) -> ApiClient:
    """Dispute Arbiter actor (defaults to admin token unless overridden)."""
    admin_tok = _env_token("AVGRS_ADMIN_TOKEN", "avgrs-admin-token")
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_ARBITER_TOKEN", admin_tok),
    )


@pytest.fixture(scope="session")
def disputer_client(base_url: str) -> ApiClient:
    """Actor client for opening disputes against non-NODE_CREATED transactions."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_DISPUTER_TOKEN", "avgrs-disputer-token"),
    )


@pytest.fixture(scope="session")
def unprivileged_client(base_url: str) -> ApiClient:
    """Authenticated non-admin actor client for `403 FORBIDDEN` checks."""
    return ApiClient(
        base_url,
        token=_env_token("AVGRS_UNPRIVILEGED_TOKEN", "avgrs-unprivileged-token"),
    )


@pytest.fixture
def active_direction(
    admin_client: ApiClient,
    proposer_client: ApiClient,
) -> dict[str, object]:
    """Create and activate a fresh isolated Direction for a single test."""
    return register_active_direction(
        admin_client,
        proposer_client=proposer_client,
    )


@pytest.fixture
def restart_server(base_url: str) -> Callable[[], None]:
    """Return a callable that restarts the target server via `AVGRS_RESTART_CMD`.

    Skips cleanly when `AVGRS_RESTART_CMD` is unset so the core conformance suite
    runs unmodified against externally managed servers. When set, executes the
    command and polls `GET /api/v1/health` over HTTP until the restarted server
    reports `status == "ok"` again (strictly black-box, zero internal imports).
    """
    restart_cmd = os.environ.get("AVGRS_RESTART_CMD", "").strip()
    if not restart_cmd:
        pytest.skip(
            "Set AVGRS_RESTART_CMD to a shell command that restarts the target "
            "AVGRS server against the same DB, blob root, and persisted logical "
            "clock to run Item 20 restart-persistence tests."
        )
    timeout_sec = float(os.environ.get("AVGRS_RESTART_TIMEOUT_SEC", "30.0"))

    def _restart() -> None:
        proc = subprocess.run(
            restart_cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=max(timeout_sec, 10.0),
            check=False,
        )
        if proc.returncode != 0:
            pytest.fail(
                f"AVGRS_RESTART_CMD failed (exit {proc.returncode}): "
                f"stdout={proc.stdout!r}, stderr={proc.stderr!r}"
            )

        client = ApiClient(base_url, token=None, timeout=5.0)
        deadline = time.monotonic() + timeout_sec
        last_error: str = "no health response received"
        while time.monotonic() < deadline:
            try:
                resp = client.get(f"{API_PREFIX}/health", auth=False)
                if resp.status == 200 and resp.json_dict().get("status") == "ok":
                    return
                last_error = f"HTTP {resp.status}: {resp.text()}"
            except (OSError, http.client.HTTPException, AssertionError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.1)

        pytest.fail(
            f"Target AVGRS server at {base_url!r} did not become healthy within "
            f"{timeout_sec:.1f}s after AVGRS_RESTART_CMD ({last_error})."
        )

    return _restart
