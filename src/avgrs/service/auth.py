"""Ingress AuthPolicy (Gate 0 — strictly separate from the 4 lifecycle Gates).

Authentication, authorization, and rate limiting live at the HTTP/MCP ingress
boundary so auth and anti-spam concerns never leak into `avgrs.core` or
`project(events, now)`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from time import time
from typing import Protocol, runtime_checkable

from avgrs.core.types import JsonObject
from avgrs.protocol.errors import ApiErrorCode
from avgrs.service.adapters import DirectionRecord, RateLimiter, WorkKind


class ActorRole(StrEnum):
    """Standard v0.1 roles used by `BearerTokenAuthPolicy`."""

    ANONYMOUS = "ANONYMOUS"
    CONTRIBUTOR = "CONTRIBUTOR"
    AUDITOR = "AUDITOR"
    EVIDENCER = "EVIDENCER"
    REVIEWER = "REVIEWER"
    DIRECTION_ADMIN = "DIRECTION_ADMIN"
    SYSTEM_ADMIN = "SYSTEM_ADMIN"


class AuthAction(StrEnum):
    """Ingress actions authorized by `AuthPolicy.authorize(...)`."""

    CREATE_DIRECTION = "CREATE_DIRECTION"
    ADMIN_DIRECTION = "ADMIN_DIRECTION"
    SUBMIT_PROPOSAL = "SUBMIT_PROPOSAL"
    UPLOAD_ARTIFACT = "UPLOAD_ARTIFACT"
    CLAIM_LEASE = "CLAIM_LEASE"
    OPEN_DISPUTE = "OPEN_DISPUTE"
    READ_DIRECTION = "READ_DIRECTION"
    READ_OBSERVABILITY = "READ_OBSERVABILITY"


@dataclass(frozen=True, slots=True)
class Actor:
    """Authenticated (or dev-mode anonymous) caller identity at the ingress layer."""

    actor_id: str
    roles: frozenset[str] = field(default_factory=frozenset)
    admin_direction_ids: frozenset[str] = field(default_factory=frozenset)
    is_authenticated: bool = True
    metadata: JsonObject = field(default_factory=dict)

    def has_role(self, role: ActorRole | str) -> bool:
        """Return `True` if this actor holds `role`."""
        return str(role) in self.roles

    def is_admin_for(self, direction_id: str) -> bool:
        """Return `True` if actor is a system admin or admin for `direction_id`."""
        return (
            ActorRole.SYSTEM_ADMIN in self.roles
            or direction_id in self.admin_direction_ids
        )


@runtime_checkable
class AuthPolicy(Protocol):
    """Ingress authentication, authorization, and rate-limiting contract (Gate 0).

    v0.1 uses Bearer API tokens -> `Actor` + role check + `RateLimiter`.
    Future Public Hub deployments swap in OAuth/GitHub/ORCID, per-Direction
    allowlists, and anti-Sybil controls behind this same interface.
    """

    def authenticate(self, authorization_header: str | None) -> Actor:
        """Resolve an HTTP `Authorization` header (or MCP credentials) to an `Actor`.

        Must raise `ServiceError(code=UNAUTHORIZED, status_code=401)` when auth is
        required and credentials are missing or invalid.
        """
        ...

    def authorize(
        self,
        actor: Actor,
        action: AuthAction,
        *,
        direction: DirectionRecord | None = None,
        work_kind: WorkKind | None = None,
        now: float | None = None,
    ) -> None:
        """Enforce authorization and rate limits for `action`.

        Must raise:
        - `ServiceError(code=UNAUTHORIZED, status_code=401)` if unauthenticated when
          authentication is required.
        - `ServiceError(code=FORBIDDEN, status_code=403)` if `actor` lacks permission
          for `(action, direction, work_kind)`.
        - `ServiceError(code=RATE_LIMITED, status_code=429)` if `RateLimiter` denies.
        """
        ...


class BearerTokenAuthPolicy:
    """v0.1 Bearer API token + role + `RateLimiter` `AuthPolicy` implementation.

    Configurable as open for local dev (`allow_open_dev=True`) or token-gated.
    """

    def __init__(
        self,
        *,
        tokens: Mapping[str, Actor] | None = None,
        rate_limiter: RateLimiter | None = None,
        allow_open_dev: bool = False,
    ) -> None:
        self._tokens: dict[str, Actor] = dict(tokens) if tokens is not None else {}
        self._rate_limiter = rate_limiter
        self._allow_open_dev = allow_open_dev

    def authenticate(self, authorization_header: str | None) -> Actor:
        """Parse `Bearer <token>` into an `Actor` (or dev actor if `allow_open_dev`)."""
        from .handlers import ServiceError

        if authorization_header is None and self._allow_open_dev:
            return Actor("local-dev", frozenset({ActorRole.SYSTEM_ADMIN}))
        scheme, _, token = (authorization_header or "").partition(" ")
        if scheme.lower() == "bearer" and token:
            actor = self._tokens.get(token)
            if actor is not None and actor.is_authenticated:
                return actor
        raise ServiceError(
            code=ApiErrorCode.UNAUTHORIZED, message="Invalid bearer token"
        )

    def authorize(
        self,
        actor: Actor,
        action: AuthAction,
        *,
        direction: DirectionRecord | None = None,
        work_kind: WorkKind | None = None,
        now: float | None = None,
    ) -> None:
        """Check actor roles, Direction admin ownership, and `RateLimiter`."""
        from .handlers import ServiceError

        if not actor.is_authenticated and not self._allow_open_dev:
            raise ServiceError(code=ApiErrorCode.UNAUTHORIZED, message="Login required")

        admin = actor.has_role(ActorRole.SYSTEM_ADMIN) or (
            direction is not None and actor.is_admin_for(direction.direction_id)
        )
        allowed = admin
        if action in {AuthAction.READ_OBSERVABILITY, AuthAction.READ_DIRECTION}:
            # When direction is supplied, future per-Direction visibility hooks here.
            allowed = actor.is_authenticated or self._allow_open_dev
        elif action == AuthAction.CLAIM_LEASE:
            role = {
                WorkKind.SEMANTIC_AUDIT: ActorRole.AUDITOR,
                WorkKind.EVIDENCE_RUN: ActorRole.EVIDENCER,
                WorkKind.ACCEPTANCE_REVIEW: ActorRole.REVIEWER,
                WorkKind.DISPUTE_REVIEW: "DISPUTE_ARBITER",
            }.get(work_kind)
            allowed |= role is not None and actor.has_role(role)
        elif action == AuthAction.UPLOAD_ARTIFACT:
            allowed |= actor.is_authenticated
        elif action != AuthAction.ADMIN_DIRECTION:
            allowed |= actor.has_role(ActorRole.CONTRIBUTOR)
        if not allowed:
            raise ServiceError(code=ApiErrorCode.FORBIDDEN, message=f"Denied {action}")
        if self._rate_limiter is not None:
            decision = self._rate_limiter.check_and_consume(
                key=f"{actor.actor_id}:{action}",
                now=time() if now is None else now,
            )
            if not decision.allowed:
                raise ServiceError(
                    code=ApiErrorCode.RATE_LIMITED,
                    message="Rate limit exceeded",
                    details={"retry_after_sec": decision.reset_after_sec},
                )
