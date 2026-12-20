"""Ingress AuthPolicy (Gate 0 — strictly separate from the 4 lifecycle Gates).

Authentication, authorization, and rate limiting live at the HTTP/MCP ingress
boundary so auth and anti-spam concerns never leak into `avgrs.core` or
`project(events, now)`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

from avgrs.core.types import JsonObject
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
    """v0.1 Bearer API token + role + `RateLimiter` `AuthPolicy` stub for M2-I.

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
        raise NotImplementedError("M2-I: implement BearerTokenAuthPolicy.authenticate")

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
        raise NotImplementedError("M2-I: implement BearerTokenAuthPolicy.authorize")
