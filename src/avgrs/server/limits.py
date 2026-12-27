"""Single-worker HTTP admission for the private beta."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import AsyncGenerator, Iterator
from contextlib import ExitStack, aclosing, contextmanager
from dataclasses import dataclass, fields
from threading import Lock
from typing import TYPE_CHECKING

from avgrs.protocol.errors import ApiErrorCode
from avgrs.service import Actor, InMemoryRateLimiter, ServiceError, SqliteStateStore
from avgrs.service.beta_storage import StorageLimits

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import StreamingResponse
    from starlette.types import ASGIApp, Receive, Scope, Send


@dataclass(frozen=True, slots=True)
class BetaLimits(StorageLimits):
    """Defaults for a small, single-worker cohort."""

    json_bytes: int = 1 << 20
    requests: int = 64
    actor_requests: int = 12
    uploads: int = 4
    actor_uploads: int = 2
    downloads: int = 8
    actor_downloads: int = 4
    streams: int = 32
    actor_streams: int = 3
    actor_burst: int = 120
    actor_refill: int = 2
    global_burst: int = 600
    global_refill: int = 60

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value < 0:
                raise ValueError(f"Invalid beta budget for {field.name}")


def _busy(delay: float = 1) -> ServiceError:
    return ServiceError(
        code=ApiErrorCode.RATE_LIMITED,
        message="Request budget exhausted",
        details={"retry_after_sec": delay if delay != float("inf") else 60},
    )


class Admission:
    """Keep slots until the last ASGI send or disconnect, including streams."""

    def __init__(self, limits: BetaLimits) -> None:
        self.limits = limits
        self._lock = Lock()
        self._active: Counter[tuple[str, str]] = Counter()
        self._global = InMemoryRateLimiter(
            capacity=limits.global_burst, refill_per_sec=limits.global_refill
        )
        self._actors = InMemoryRateLimiter(
            capacity=limits.actor_burst, refill_per_sec=limits.actor_refill
        )

    @contextmanager
    def slot(self, kind: str, key: str, limit: int) -> Iterator[None]:
        bucket = (kind, key)
        with self._lock:
            if self._active[bucket] >= limit:
                raise _busy()
            self._active[bucket] += 1
        try:
            yield
        finally:
            with self._lock:
                self._active[bucket] -= 1
                if not self._active[bucket]:
                    del self._active[bucket]

    def admit(self, request: Request, actor: Actor, operation: str) -> None:
        stack: ExitStack = request.state.beta_slots
        key = actor.effective_actor_id
        decision = self._actors.check_and_consume(key=key, now=time.monotonic())
        if not decision.allowed:
            raise _busy(decision.reset_after_sec)
        limits = self.limits
        stack.enter_context(self.slot("request", key, limits.actor_requests))
        if operation == "uploadArtifact":
            stack.enter_context(self.slot("upload", "", limits.uploads))
            stack.enter_context(self.slot("upload", key, limits.actor_uploads))
        elif operation == "downloadArtifact":
            stack.enter_context(self.slot("download", "", limits.downloads))
            stack.enter_context(self.slot("download", key, limits.actor_downloads))
        elif operation == "stream":
            stack.enter_context(self.slot("stream", "", limits.streams))
            stack.enter_context(self.slot("stream", key, limits.actor_streams))

    def begin(self, stack: ExitStack) -> None:
        decision = self._global.check_and_consume(key="", now=time.monotonic())
        if not decision.allowed:
            raise _busy(decision.reset_after_sec)
        stack.enter_context(self.slot("request", "", self.limits.requests))


class BetaMiddleware:
    def __init__(self, app: ASGIApp, admission: Admission) -> None:
        self.app = app
        self.admission = admission

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from starlette.responses import JSONResponse

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with ExitStack() as stack:
            try:
                self.admission.begin(stack)
            except ServiceError as exc:
                await JSONResponse(exc.to_envelope(), status_code=429)(
                    scope, receive, send
                )
                return
            scope.setdefault("state", {})["beta_slots"] = stack
            await self.app(scope, receive, send)


def check_length(request: Request, limit: int, *, artifact: bool = False) -> None:
    raw = request.headers.get("content-length")
    if raw is None:
        return
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 20 or int(raw) > limit:
        raise too_large(artifact=artifact)


def too_large(*, artifact: bool = False) -> ServiceError:
    return ServiceError(
        code=ApiErrorCode.ARTIFACT_SIZE_EXCEEDED
        if artifact
        else ApiErrorCode.SCHEMA_VALIDATION_FAILED,
        status_code=413,
        message="Request body exceeds size limit",
    )


async def bounded_body(request: Request, limit: int) -> bytes:
    check_length(request, limit)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise too_large()
        data.extend(chunk)
    return bytes(data)


def beta_events(
    events: AsyncGenerator[str], actor: Actor, store: SqliteStateStore
) -> StreamingResponse:
    """Revalidate independently of event delivery, even on a blocked send."""
    import anyio
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import StreamingResponse

    class CheckedStream(StreamingResponse):
        async def stream_response(self, send: Send) -> None:
            async def monitor() -> None:
                while True:
                    await anyio.sleep(0.25)
                    if not await run_in_threadpool(
                        store.beta_stream_active, actor, time.time()
                    ):
                        group.cancel_scope.cancel()
                        return

            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
            async with aclosing(events), anyio.create_task_group() as group:
                group.start_soon(monitor)
                async for event in events:
                    await send(
                        {
                            "type": "http.response.body",
                            "body": event.encode(),
                            "more_body": True,
                        }
                    )
                group.cancel_scope.cancel()
            with anyio.move_on_after(0.5):
                await send({"type": "http.response.body", "body": b""})

    return CheckedStream(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
