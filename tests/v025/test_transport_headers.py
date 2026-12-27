from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Iterable
from http import HTTPStatus
from http.client import BadStatusLine, HTTPException

import pytest

from avgrs.client import http_client
from avgrs.client.errors import (
    ApiClientError,
    ApiErrorCode,
    LeaseExpiredError,
    StageInvalidatedError,
)
from avgrs.client.http_client import AvgrsClient

ORIGIN = "https://agent.example:8443"
PAT = "fake-avgrs-pat"
SERVICE = "fake-service-secret"
EXTRA_HEADERS = {"X-Ingress-Token": SERVICE}
ARTIFACT_CHUNKS = (b"abc", b"def", b"ghi")
ARTIFACT = b"".join(ARTIFACT_CHUNKS)
DIGEST = hashlib.sha256(ARTIFACT).hexdigest()


class Reply(io.BytesIO):
    def __init__(self, status: HTTPStatus, body: bytes = b"", **headers: str) -> None:
        super().__init__(body)
        self.status = status
        self.headers = headers
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name)


class LocalTransport:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[tuple[str, str, dict[str, str], tuple[bytes, ...]]] = []
        self.origins: list[tuple[str, int | None]] = []
        self.replies: list[Reply | ConnectionError | HTTPException] = []
        self.require_service = True
        self.closes = 0
        monkeypatch.setattr(http_client, "HTTPSConnection", self.connect)
        monkeypatch.setattr(http_client, "HTTPConnection", self.connect)

    def connect(self, host: str, port: int | None, *, timeout: float) -> LocalTransport:
        self.origins.append((host, port))
        return self

    def request(
        self,
        method: str,
        target: str,
        body: bytes | Iterable[bytes] | None,
        headers: dict[str, str],
    ) -> None:
        chunks = (body,) if isinstance(body, bytes) else tuple(body or ())
        self.requests.append((method, target, headers.copy(), chunks))

    def set_debuglevel(self, level: int) -> None:
        assert level == 0

    def getresponse(self) -> Reply:
        _, _, headers, _ = self.requests[-1]
        if self.require_service and headers.get("X-Ingress-Token") != SERVICE:
            return Reply(HTTPStatus.FORBIDDEN, b"<html>Access denied</html>")
        if headers.get("Authorization") != f"Bearer {PAT}":
            return Reply(HTTPStatus.UNAUTHORIZED)
        reply = self.replies.pop(0)
        if isinstance(reply, (ConnectionError, HTTPException)):
            raise reply
        return reply

    def close(self) -> None:
        self.closes += 1


@pytest.mark.parametrize(
    "header",
    [
        "aUtHoRiZaTiOn",
        "Host",
        "Content-Length",
        "Transfer-Encoding",
        "Idempotency-Key",
        "Content-Type",
        "X-Expected-Sha256",
        "X-Forwarded-Host",
    ],
)
def test_protected_headers(header: str) -> None:
    with pytest.raises(ValueError) as exc:
        AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers={header: SERVICE})
    assert SERVICE not in str(exc.value)


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Token": "secret\r\nAuthorization: bypass"},
        {"X Token": SERVICE},
        {"X-Key": "non-latin-1 \u20ac"},
        {"X-Key": "first", "x-key": "second"},
    ],
)
def test_invalid_headers_are_rejected_without_echo(headers: dict[str, str]) -> None:
    with pytest.raises(ValueError) as exc:
        AvgrsClient(ORIGIN, extra_headers=headers)
    assert all(value not in str(exc.value) for value in headers.values())


def test_headers_are_bound_to_the_original_https_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = LocalTransport(monkeypatch)
    with pytest.raises(ValueError, match="HTTPS"):
        AvgrsClient("http://localhost", extra_headers=EXTRA_HEADERS)
    client = AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers=EXTRA_HEADERS)
    for target in (
        "https://elsewhere.example:8443",
        "https://agent.example",
        "http://agent.example:8443",
    ):
        client.base_url = target
        with pytest.raises(ValueError, match="origin"):
            client.get_test_clock()
    assert not transport.origins


@pytest.mark.parametrize(
    ("headers", "token", "status"),
    [(EXTRA_HEADERS, None, 401), ({"X-Ingress-Token": "wrong"}, PAT, 403)],
)
def test_independent_credential_rejection_stops_immediately(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    token: str | None,
    status: int,
) -> None:
    transport = LocalTransport(monkeypatch)
    client = AvgrsClient(ORIGIN, bearer_token=token, extra_headers=headers)
    with pytest.raises(ApiClientError) as exc:
        client.get_test_clock()
    assert exc.value.status_code == status
    assert len(transport.requests) == transport.closes == 1


def test_redirect_is_never_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = LocalTransport(monkeypatch)
    transport.replies.append(
        Reply(
            HTTPStatus.TEMPORARY_REDIRECT, Location=f"https://other.example/{SERVICE}"
        )
    )
    client = AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers=EXTRA_HEADERS)
    with pytest.raises(ApiClientError) as exc:
        client.get_test_clock()
    assert exc.value.status_code == 307
    assert SERVICE not in str(exc.value)
    assert transport.origins == [("agent.example", 8443)]


def test_error_envelopes_redact_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = LocalTransport(monkeypatch)
    reply = {
        "error": {
            "code": f"REJECTED-{SERVICE}",
            "message": f"denied {SERVICE}",
            "details": {SERVICE: [{PAT: PAT}]},
        }
    }
    transport.replies.append(
        Reply(HTTPStatus.FORBIDDEN, json.dumps(reply).encode(), **{"X-Request-Id": PAT})
    )
    client = AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers=EXTRA_HEADERS)
    with pytest.raises(ApiClientError) as caught:
        client.get_test_clock()
    error = caught.value
    assert error.code == "REJECTED-[redacted]"
    for secret in (PAT, SERVICE):
        assert secret not in str(error)
        assert secret not in repr(error)
        assert secret not in str(error.request_id)


@pytest.mark.parametrize(
    ("code", "error_type"),
    [
        (ApiErrorCode.STAGE_INVALIDATED, StageInvalidatedError),
        (ApiErrorCode.LEASE_EXPIRED, LeaseExpiredError),
    ],
)
def test_short_credentials_preserve_typed_lease_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: ApiErrorCode,
    error_type: type[StageInvalidatedError] | type[LeaseExpiredError],
) -> None:
    transport = LocalTransport(monkeypatch)
    headers = {**EXTRA_HEADERS, "X-Short-Secret": "e", "X-Short-Id": "E"}
    reply = {
        "error": {
            "code": code.value,
            "message": f"e:{SERVICE}",
            "details": {"lease_id": "id-e", "pinned_tx_id": "tx-3", "E": [{"e": "e"}]},
        }
    }
    transport.replies.append(
        Reply(HTTPStatus.CONFLICT, json.dumps(reply).encode(), **{"X-Request-Id": "E"})
    )
    client = AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers=headers)
    with pytest.raises(error_type) as caught:
        client.get_test_clock()
    error = caught.value
    assert error.code is code
    assert error.message == "[redacted]:[redacted]"
    assert error.request_id == "[redacted]"
    assert error.lease_id == error.details["lease_id"] == "id-[redacted]"
    assert error.details["[redacted]"] == [{"[redacted]": "[redacted]"}]
    if isinstance(error, StageInvalidatedError):
        assert error.pinned_tx_id == error.details["pinned_tx_id"] == "tx-3"


def test_malformed_status_line_does_not_echo_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = LocalTransport(monkeypatch)
    transport.replies.append(BadStatusLine(f"Rejected service credential {SERVICE}"))
    client = AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers=EXTRA_HEADERS)
    with pytest.raises(HTTPException) as caught:
        client.get_test_clock()
    assert SERVICE not in str(caught.value)
    assert caught.value.__suppress_context__
    assert len(transport.requests) == transport.closes == 1


def test_streaming_artifacts_with_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = LocalTransport(monkeypatch)
    downloaded = Reply(HTTPStatus.OK, ARTIFACT)
    transport.replies.extend(
        [
            Reply(
                HTTPStatus.CREATED,
                json.dumps(
                    {
                        "sha256": DIGEST,
                        "size_bytes": len(ARTIFACT),
                        "created_at": 1.0,
                        "media_type": "application/octet-stream",
                    }
                ).encode(),
            ),
            downloaded,
        ]
    )
    headers = dict(EXTRA_HEADERS)
    client = AvgrsClient(ORIGIN, bearer_token=PAT, chunk_size=3, extra_headers=headers)
    headers.clear()
    artifact = client.upload_artifact(
        iter(ARTIFACT_CHUNKS),
        media_type="application/octet-stream",
        expected_sha256=DIGEST,
        idempotency_key="upload-1",
    )
    assert artifact.sha256 == DIGEST
    dest = io.BytesIO()
    assert client.download_artifact(artifact.sha256, dest=dest) == len(ARTIFACT)
    assert dest.getvalue() == ARTIFACT
    assert downloaded.read_sizes == [3, 3, 3, 3]
    post, get = transport.requests
    assert post[:2] == ("POST", "/api/v1/artifacts")
    assert post[3] == ARTIFACT_CHUNKS
    assert post[2]["Content-Type"] == "application/octet-stream"
    assert post[2]["X-Expected-Sha256"] == DIGEST
    assert post[2]["Idempotency-Key"] == "upload-1"
    assert get[:2] == ("GET", f"/api/v1/artifacts/{DIGEST}")
    for request in (post, get):
        assert request[2]["Authorization"] == f"Bearer {PAT}"
        assert request[2]["X-Ingress-Token"] == SERVICE


def test_ordinary_http_client_without_extra_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = LocalTransport(monkeypatch)
    transport.require_service = False
    transport.replies.append(Reply(HTTPStatus.OK, b'{"now": 6.5}'))
    assert AvgrsClient("http://localhost", bearer_token=PAT).get_test_clock() == 6.5
    assert transport.requests[0][2] == {
        "Authorization": f"Bearer {PAT}",
        "User-Agent": "avgrs-python-client/0.1.0",
    }


def test_safe_retries_are_bounded_and_writes_are_not_replayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = LocalTransport(monkeypatch)
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", waits.append)
    client = AvgrsClient(ORIGIN, bearer_token=PAT, extra_headers=EXTRA_HEADERS)
    transport.replies.extend(
        [
            ConnectionResetError(),
            Reply(HTTPStatus.SERVICE_UNAVAILABLE),
            Reply(HTTPStatus.OK, b'{"now": 6.5}'),
        ]
    )
    assert client.get_test_clock() == 6.5
    assert len(transport.requests) == transport.closes == 3
    first, second = waits
    assert 0 < first <= 0.25
    assert 0 < second <= 0.5

    transport.replies.extend([Reply(HTTPStatus.BAD_GATEWAY) for _ in range(4)])
    with pytest.raises(ApiClientError) as exc:
        client.head_artifact(DIGEST)
    assert exc.value.status_code == 502
    assert len(transport.requests) == transport.closes == 6

    with pytest.raises(ApiClientError) as exc:
        client.upload_artifact(
            iter(ARTIFACT_CHUNKS), media_type="application/octet-stream"
        )
    assert exc.value.status_code == 502
    assert len(transport.requests) == transport.closes == 7
    assert len(waits) == 4


@pytest.mark.parametrize("status", [401, 403])
def test_denied_heartbeat_stops_worker(status):
    import time
    from unittest.mock import Mock

    from avgrs.client import LeaseWorker, SubmissionPayload, WorkerConfig
    from avgrs.protocol.schemas import WorkKind

    client = Mock()
    client.claim_lease.return_value.lease_until = time.time() + 60
    error = ApiClientError(status, "FORBIDDEN", "access denied")
    client.renew_lease.side_effect = error

    def handler(item, cancel):
        assert cancel.wait(timeout=2)
        return SubmissionPayload({})

    worker = LeaseWorker(
        client,
        WorkerConfig(WorkKind.EVIDENCE_RUN, "agent", renew_interval_sec=0.01),
        handler,
    )
    ticks = worker.run_forever(max_iterations=2)
    assert len(ticks) == 1 and ticks[0].error is error
    assert worker.is_stopped
    client.claim_lease.assert_called_once()
    client.submit_lease.assert_not_called()
    client.release_lease.assert_not_called()
