"""Ingress AuthPolicy (Gate 0 — strictly separate from the 4 lifecycle Gates).

Authentication, authorization, and rate limiting live at the HTTP/MCP ingress
boundary so auth and anti-spam concerns never leak into `avgrs.core` or
`project(events, now)`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from time import time
from typing import Never, Protocol, runtime_checkable

from avgrs.core.types import JsonObject
from avgrs.protocol.errors import ApiErrorCode
from avgrs.service.adapters import (
    Clock,
    DirectionRecord,
    InMemoryRateLimiter,
    RateLimiter,
    SqliteStateStore,
    WorkKind,
)

from . import governance
from .scheduling import ReputationConfig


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
    REQUEST_REPIN = "REQUEST_REPIN"
    MANAGE_TOKENS = "MANAGE_TOKENS"
    CREATE_INVITE = "CREATE_INVITE"


@dataclass(frozen=True, slots=True)
class Actor:
    """Authenticated (or dev-mode anonymous) caller identity at the ingress layer."""

    actor_id: str
    roles: frozenset[str] = field(default_factory=frozenset)
    admin_direction_ids: frozenset[str] = field(default_factory=frozenset)
    is_authenticated: bool = True
    metadata: JsonObject = field(default_factory=dict)
    sponsor_actor_id: str | None = None
    scopes: frozenset[str] | None = None
    token_id: str | None = None
    capability_tags: frozenset[str] = frozenset()

    @property
    def effective_actor_id(self) -> str:
        """Canonical owner of every credential and sponsored worker identity."""
        return self.sponsor_actor_id or self.actor_id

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

    def _lease_actors(self) -> tuple[Actor, ...]:
        return tuple(self._tokens.values())

    def worker_profiles(self) -> dict[str, frozenset[str]]:
        profiles: dict[str, frozenset[str]] = {}
        for actor in self._lease_actors():
            sponsor = actor.effective_actor_id
            profiles[sponsor] = (
                profiles.get(sponsor, frozenset()) | actor.capability_tags
            )
        return profiles

    def lease_sponsors(self, work_kind: WorkKind) -> dict[str, frozenset[str] | None]:
        """Return sponsors with a credential that can claim this kind of work."""
        sponsors: dict[str, frozenset[str] | None] = {}
        for actor in self._lease_actors():
            if not actor.is_authenticated or (
                actor.scopes is not None and AuthAction.CLAIM_LEASE not in actor.scopes
            ):
                continue
            sponsor = actor.effective_actor_id
            if actor.has_role(_WORKER_ROLES[work_kind]) or (
                actor.has_role(ActorRole.SYSTEM_ADMIN)
                and work_kind in {WorkKind.DISPUTE_REVIEW, WorkKind.REPIN_REVIEW}
            ):
                sponsors[sponsor] = None
            elif sponsor not in sponsors or sponsors[sponsor] is not None:
                sponsors[sponsor] = (
                    sponsors.get(sponsor) or frozenset()
                ) | actor.admin_direction_ids
        return sponsors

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
        if actor.scopes is not None and action not in actor.scopes:
            raise ServiceError(
                code=ApiErrorCode.FORBIDDEN, message="Token scope denied"
            )

        admin = actor.has_role(ActorRole.SYSTEM_ADMIN) or (
            direction is not None and actor.is_admin_for(direction.direction_id)
        )
        allowed = admin
        if action in {
            AuthAction.READ_OBSERVABILITY,
            AuthAction.READ_DIRECTION,
            AuthAction.OPEN_DISPUTE,
            AuthAction.MANAGE_TOKENS,
        }:
            # When direction is supplied, future per-Direction visibility hooks here.
            allowed = actor.is_authenticated or self._allow_open_dev
        elif action == AuthAction.CLAIM_LEASE:
            role = _WORKER_ROLES.get(work_kind)
            allowed |= role is not None and actor.has_role(role)
        elif action == AuthAction.UPLOAD_ARTIFACT:
            allowed |= actor.is_authenticated
        elif action == AuthAction.CREATE_INVITE:
            allowed = actor.has_role(ActorRole.SYSTEM_ADMIN)
        elif action != AuthAction.ADMIN_DIRECTION:
            allowed |= actor.has_role(ActorRole.CONTRIBUTOR)
        if not allowed:
            raise ServiceError(code=ApiErrorCode.FORBIDDEN, message=f"Denied {action}")
        if self._rate_limiter is not None:
            decision = self._rate_limiter.check_and_consume(
                key=f"{actor.effective_actor_id}:{action}",
                now=time() if now is None else now,
            )
            if not decision.allowed:
                raise ServiceError(
                    code=ApiErrorCode.RATE_LIMITED,
                    message="Rate limit exceeded",
                    details={"retry_after_sec": decision.reset_after_sec},
                )


_WORKER_ROLES = {
    WorkKind.SEMANTIC_AUDIT: ActorRole.AUDITOR,
    WorkKind.EVIDENCE_RUN: ActorRole.EVIDENCER,
    WorkKind.ACCEPTANCE_REVIEW: ActorRole.REVIEWER,
    WorkKind.ATTRIBUTION_REVIEW: ActorRole.REVIEWER,
    WorkKind.DISPUTE_REVIEW: "DISPUTE_ARBITER",
    WorkKind.REPIN_REVIEW: "DISPUTE_ARBITER",
}

_BETA_MAX_TTL = 30 * 86400
_BETA_INVITE_ROLES = frozenset({ActorRole.CONTRIBUTOR, *_WORKER_ROLES.values()})
_BETA_AGENT_SCOPES = frozenset(
    {
        AuthAction.READ_DIRECTION,
        AuthAction.READ_OBSERVABILITY,
        AuthAction.SUBMIT_PROPOSAL,
        AuthAction.UPLOAD_ARTIFACT,
        AuthAction.CLAIM_LEASE,
        AuthAction.OPEN_DISPUTE,
        AuthAction.REQUEST_REPIN,
    }
)


@dataclass(frozen=True, slots=True)
class TokenMetadata:
    """Public metadata for one personal access token."""

    token_id: str
    actor_id: str
    label: str
    scopes: tuple[str, ...] | None
    expires_at: float | None
    revoked_at: float | None
    last_used_at: float | None
    created_at: float


class SqliteTokenAuthPolicy(BearerTokenAuthPolicy):
    """SQLite Gate 0 with scoped PATs and single-use invitation codes."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        clock: Clock,
        rate_limiter: RateLimiter | None = None,
        enable_free_registration: bool = False,
        state_store: SqliteStateStore | None = None,
        reputation_config: ReputationConfig | None = None,
        beta: bool = False,
    ) -> None:
        super().__init__(rate_limiter=rate_limiter or InMemoryRateLimiter())
        if state_store is None:
            if db_path is None:
                raise ValueError("SQLite authentication requires a database")
            state_store = SqliteStateStore(db_path)
        self.store = state_store
        self._clock = clock
        self._beta = beta
        if beta and enable_free_registration:
            raise ValueError("Free registration is unavailable in beta")
        self.enable_free_registration = enable_free_registration
        self._rep_config = reputation_config or ReputationConfig()
        self._db = self.store._db
        with self.store._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS users(
                  actor_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                  roles TEXT NOT NULL, admin_direction_ids TEXT NOT NULL,
                  created_at REAL NOT NULL, disabled_at REAL,
                  invited_by TEXT);
                CREATE TABLE IF NOT EXISTS api_tokens(
                  token_id TEXT PRIMARY KEY, actor_id TEXT REFERENCES users(actor_id),
                  token_hash TEXT UNIQUE NOT NULL, label TEXT NOT NULL, scopes TEXT,
                  expires_at REAL, revoked_at REAL, last_used_at REAL,
                  created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS invites(
                  invite_hash TEXT PRIMARY KEY, label TEXT NOT NULL,
                  roles TEXT NOT NULL,
                  existing_actor_id TEXT REFERENCES users(actor_id),
                  expires_at REAL NOT NULL, used_at REAL,
                  created_by TEXT, used_by_actor_id TEXT);
                CREATE INDEX IF NOT EXISTS api_tokens_by_actor
                  ON api_tokens(actor_id);
            """)
            governance.migrate_invites(self._db)
            user_cols = {row[1] for row in self._db.execute("PRAGMA table_info(users)")}
            if "invited_by" not in user_cols:
                self._db.execute("ALTER TABLE users ADD COLUMN invited_by TEXT")

    @staticmethod
    def _error(code: ApiErrorCode, message: str) -> Never:
        from .handlers import ServiceError

        raise ServiceError(code=code, message=message)

    @staticmethod
    def _secret_hash(salt: str, secret: str) -> str:
        return hashlib.sha256(f"{salt}:{secret}".encode()).hexdigest()

    @classmethod
    def _matches_token(cls, stored: str, raw: str) -> bool:
        salt, _, digest = stored.partition("$")
        return secrets.compare_digest(digest, cls._secret_hash(salt, raw))

    @staticmethod
    def _slug(raw: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")

    def _create_user(
        self,
        actor_id: str,
        display_name: str,
        roles: frozenset[str],
        now: float,
        *,
        invited_by: str | None = None,
    ) -> Actor:
        if not actor_id or len(actor_id) > 100 or len(display_name) > 200:
            self._error(ApiErrorCode.SCHEMA_VALIDATION_FAILED, "Invalid username")
        try:
            self._db.execute(
                "INSERT INTO users(actor_id,display_name,roles,admin_direction_ids,"
                "created_at,disabled_at,invited_by) VALUES(?,?,?,?,?,NULL,?)",
                (
                    actor_id,
                    display_name,
                    json.dumps(sorted(roles)),
                    "[]",
                    now,
                    invited_by,
                ),
            )
        except sqlite3.IntegrityError:
            self._error(ApiErrorCode.IDEMPOTENCY_CONFLICT, "Username is already taken")
        cfg = self._rep_config
        rep = (
            max(cfg.initial_rep, cfg.dispute_min_rep, cfg.repin_min_rep)
            if ActorRole.SYSTEM_ADMIN in roles
            else cfg.initial_rep
        )
        self.store.set_actor_reputation(actor_id, rep=rep, created_at=now, now=now)
        return Actor(actor_id, roles)

    def _user(self, actor_id: str) -> Actor | None:
        row = self._db.execute(
            "SELECT roles,admin_direction_ids FROM users WHERE actor_id=? "
            "AND disabled_at IS NULL",
            (actor_id,),
        ).fetchone()
        return (
            Actor(
                actor_id, frozenset(json.loads(row[0])), frozenset(json.loads(row[1]))
            )
            if row
            else None
        )

    def _lease_actors(self) -> tuple[Actor, ...]:
        with self.store.transaction(write=False):
            rows = self._db.execute(
                "SELECT DISTINCT actor_id,scopes FROM api_tokens "
                "WHERE revoked_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?)",
                (self._clock.now(),),
            ).fetchall()
            actors = []
            for actor_id, raw_scopes in rows:
                actor = self._user(actor_id)
                if actor is None:
                    continue
                if raw_scopes is not None:
                    actor = replace(
                        actor,
                        scopes=frozenset(json.loads(raw_scopes)),
                        roles=actor.roles
                        - {ActorRole.SYSTEM_ADMIN, ActorRole.DIRECTION_ADMIN},
                        admin_direction_ids=frozenset(),
                    )
                actors.append(actor)
            return tuple(actors)

    def bootstrap_admin(
        self,
        *,
        actor_id: str = "owner",
        display_name: str = "Owner",
        token: str | None = None,
    ) -> tuple[Actor, str]:
        now = self._clock.now()
        with self.store.transaction():
            if token is not None:
                existing = self._db.execute(
                    "SELECT actor_id,token_hash FROM api_tokens "
                    "WHERE token_id='bootstrap'"
                ).fetchone()
                if existing:
                    if existing[0] != actor_id or not self._matches_token(
                        existing[1], token
                    ):
                        raise ValueError(
                            "Bootstrap credential differs from the stored owner"
                        )
                    return Actor(
                        actor_id,
                        frozenset({ActorRole.SYSTEM_ADMIN}),
                        token_id="bootstrap",
                    ), token
            actor = self._create_user(
                actor_id,
                display_name,
                frozenset({ActorRole.SYSTEM_ADMIN}),
                now,
            )
            metadata, raw = self._mint(
                actor_id,
                "Bootstrap owner",
                None,
                None,
                now,
                bootstrap=token,
            )
            return replace(actor, token_id=metadata.token_id), raw

    def _mint(
        self,
        actor_id: str,
        label: str,
        scopes: frozenset[str] | None,
        expires_at: float | None,
        now: float,
        *,
        bootstrap: str | None = None,
    ) -> tuple[TokenMetadata, str]:
        token_id = "bootstrap" if bootstrap is not None else secrets.token_hex(16)
        raw = (
            bootstrap
            if bootstrap is not None
            else (f"avgrs_pat_{token_id}.{secrets.token_urlsafe(32)}")
        )
        scope_list = tuple(sorted(scopes)) if scopes is not None else None
        salt = secrets.token_hex(16)
        self._db.execute(
            "INSERT INTO api_tokens VALUES(?,?,?,?,?,?,NULL,NULL,?)",
            (
                token_id,
                actor_id,
                f"{salt}${self._secret_hash(salt, raw)}",
                label,
                json.dumps(scope_list) if scope_list is not None else None,
                expires_at,
                now,
            ),
        )
        return TokenMetadata(
            token_id,
            actor_id,
            label,
            scope_list,
            expires_at,
            None,
            None,
            now,
        ), raw

    def authenticate(self, authorization_header: str | None) -> Actor:
        scheme, _, raw = (authorization_header or "").partition(" ")
        if scheme.lower() != "bearer" or not raw:
            self._error(ApiErrorCode.UNAUTHORIZED, "Invalid bearer token")
        selector, separator, _ = raw.removeprefix("avgrs_pat_").partition(".")
        token_id = (
            selector if raw.startswith("avgrs_pat_") and separator else "bootstrap"
        )
        now = self._clock.now()
        with self.store.transaction():
            row = self._db.execute(
                """SELECT actor_id,token_hash,scopes FROM api_tokens WHERE token_id=?
                   AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)""",
                (token_id, now),
            ).fetchone()
            if row is None or not self._matches_token(row[1], raw):
                self._error(ApiErrorCode.UNAUTHORIZED, "Invalid bearer token")
            actor = self._user(row[0])
            if actor is None:
                self._error(ApiErrorCode.UNAUTHORIZED, "Invalid bearer token")
            self._db.execute(
                "UPDATE api_tokens SET last_used_at=? WHERE token_id=?",
                (now, token_id),
            )
            scopes = frozenset(json.loads(row[2])) if row[2] is not None else None
            if scopes is not None:
                actor = replace(
                    actor,
                    roles=actor.roles
                    - {
                        ActorRole.SYSTEM_ADMIN,
                        ActorRole.DIRECTION_ADMIN,
                    },
                    admin_direction_ids=frozenset(),
                )
            return replace(actor, scopes=scopes, token_id=token_id)

    def _expiration(self, expires_at: float | None, now: float) -> None:
        if expires_at is not None and (
            not math.isfinite(expires_at) or expires_at <= now
        ):
            self._error(ApiErrorCode.SCHEMA_VALIDATION_FAILED, "Invalid expiration")

    def _check_beta_invite(
        self, roles: frozenset[str], existing_actor_id: str | None
    ) -> None:
        if self._beta and (
            existing_actor_id is not None
            or not roles
            or not roles <= _BETA_INVITE_ROLES
        ):
            self._error(ApiErrorCode.FORBIDDEN, "Beta requires a new ordinary account")

    def create_invite(
        self,
        *,
        created_by: Actor,
        label: str,
        roles: frozenset[str],
        expires_at: float,
        existing_actor_id: str | None = None,
    ) -> str:
        _, code = self.issue_invite(
            created_by=created_by,
            label=label,
            roles=roles,
            expires_at=expires_at,
            existing_actor_id=existing_actor_id,
        )
        return code

    def issue_invite(
        self,
        *,
        created_by: Actor,
        label: str,
        roles: frozenset[str],
        expires_at: float,
        existing_actor_id: str | None = None,
    ) -> tuple[str, str]:
        now = self._clock.now()
        self.authorize(created_by, AuthAction.CREATE_INVITE, now=now)
        self._expiration(expires_at, now)
        if roles - ({r.value for r in ActorRole} | {"DISPUTE_ARBITER"}):
            self._error(ApiErrorCode.SCHEMA_VALIDATION_FAILED, "Unknown invite role")
        self._check_beta_invite(roles, existing_actor_id)
        invite_id = secrets.token_hex(16)
        code = f"{secrets.token_hex(16)}.{secrets.token_urlsafe(32)}"
        with self.store.transaction():
            if existing_actor_id is not None and self._user(existing_actor_id) is None:
                self._error(ApiErrorCode.NOT_FOUND, "Unknown active account")
            self._db.execute(
                "INSERT INTO invites(invite_hash,label,roles,existing_actor_id,"
                "expires_at,used_at,created_by,used_by_actor_id,invite_id,created_at) "
                "VALUES(?,?,?,?,?,NULL,?,NULL,?,?)",
                (
                    self._secret_hash(code.partition(".")[0], code),
                    label,
                    json.dumps(sorted(roles)),
                    existing_actor_id,
                    expires_at,
                    created_by.effective_actor_id,
                    invite_id,
                    now,
                ),
            )
            governance.record_action(
                self._db, created_by.effective_actor_id, "create_invite", invite_id, now
            )
        return invite_id, code

    def record_invite_failure(self, actor: Actor, code: ApiErrorCode) -> None:
        with self.store.transaction():
            governance.record_action(
                self._db,
                actor.effective_actor_id,
                "create_invite",
                "unknown",
                self._clock.now(),
                code.value,
            )

    def _limit_public(self, action: str, client_id: str, now: float) -> None:
        if not self._rate_limiter.check_and_consume(
            key=f"{action}:{client_id}",
            now=now,
        ).allowed:
            self._error(ApiErrorCode.RATE_LIMITED, "Rate limit exceeded")

    def accept_invite(
        self,
        *,
        invite_code: str,
        username: str,
        client_id: str = "local",
    ) -> tuple[Actor, str]:
        now = self._clock.now()
        self._limit_public("accept_invite", client_id, now)
        digest = self._secret_hash(invite_code.partition(".")[0], invite_code)
        with self.store.transaction():
            row = self._db.execute(
                "SELECT roles,existing_actor_id,expires_at,used_at,created_by "
                "FROM invites WHERE invite_hash=? AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
            if row is None or row[2] <= now:
                self._error(ApiErrorCode.NOT_FOUND, "Invite is unavailable")
            if row[3] is not None:
                self._error(ApiErrorCode.IDEMPOTENCY_CONFLICT, "Invite already used")
            roles = frozenset(json.loads(row[0]))
            self._check_beta_invite(roles, row[1])
            if row[1] is None:
                actor = self._create_user(
                    self._slug(username),
                    username,
                    roles,
                    now,
                    invited_by=row[4],
                )
            else:
                actor = self._user(row[1])
                if actor is None:
                    self._error(ApiErrorCode.NOT_FOUND, "Account is unavailable")
            expires_at = now + _BETA_MAX_TTL if self._beta else None
            metadata, token = self._mint(
                actor.actor_id, "Invited", None, expires_at, now
            )
            self._db.execute(
                "UPDATE invites SET used_at=?, used_by_actor_id=? WHERE invite_hash=?",
                (now, actor.actor_id, digest),
            )
            return replace(actor, token_id=metadata.token_id), token

    def register(self, actor_id: str, *, client_id: str = "local") -> tuple[Actor, str]:
        if not self.enable_free_registration:
            self._error(ApiErrorCode.NOT_FOUND, "Registration unavailable")
        now = self._clock.now()
        self._limit_public("register", client_id, now)
        roles = frozenset(
            {
                ActorRole.CONTRIBUTOR,
                ActorRole.AUDITOR,
                ActorRole.EVIDENCER,
                ActorRole.REVIEWER,
            }
        )
        with self.store.transaction():
            actor = self._create_user(self._slug(actor_id), actor_id, roles, now)
            _, token = self._mint(actor.actor_id, "Registration", None, None, now)
            return actor, token

    def mint_token(
        self,
        *,
        actor: Actor,
        label: str,
        scopes: frozenset[str] | None = None,
        expires_at: float | None = None,
    ) -> tuple[TokenMetadata, str]:
        now = self._clock.now()
        if not actor.is_authenticated or (
            actor.scopes is not None
            and (
                scopes is None
                or not scopes <= actor.scopes
                or AuthAction.MANAGE_TOKENS not in actor.scopes
            )
        ):
            self._error(ApiErrorCode.FORBIDDEN, "Cannot delegate these token scopes")
        self.authorize(actor, AuthAction.MANAGE_TOKENS, now=now)
        if scopes is not None and scopes - {a.value for a in AuthAction}:
            self._error(ApiErrorCode.SCHEMA_VALIDATION_FAILED, "Unknown token scope")
        self._expiration(expires_at, now)
        if self._beta:
            if (
                not label.strip()
                or expires_at is None
                or expires_at > now + _BETA_MAX_TTL
            ):
                self._error(
                    ApiErrorCode.SCHEMA_VALIDATION_FAILED,
                    "Beta tokens require a name and an expiry within 30 days",
                )
            # Only the local bootstrap can issue a full owner browser credential.
            owner_session = (
                scopes is None
                and actor.token_id == "bootstrap"
                and actor.has_role(ActorRole.SYSTEM_ADMIN)
            )
            if not owner_session and (not scopes or not scopes <= _BETA_AGENT_SCOPES):
                self._error(ApiErrorCode.FORBIDDEN, "Beta requires agent scopes")
        with self.store.transaction():
            if self._user(actor.actor_id) is None:
                self._error(ApiErrorCode.UNAUTHORIZED, "Account is unavailable")
            if actor.token_id is not None:
                row = self._db.execute(
                    "SELECT expires_at,revoked_at FROM api_tokens "
                    "WHERE token_id=? AND actor_id=?",
                    (actor.token_id, actor.actor_id),
                ).fetchone()
                if (
                    not row
                    or row[1] is not None
                    or (row[0] is not None and row[0] <= now)
                ):
                    self._error(ApiErrorCode.UNAUTHORIZED, "Token is unavailable")
                if row[0] is not None:
                    expires_at = (
                        min(expires_at, row[0]) if expires_at is not None else row[0]
                    )
            return self._mint(actor.actor_id, label, scopes, expires_at, now)

    def recover_participant(self, *, actor: Actor, actor_id: str) -> str:
        """Local operator only. Rotate the participant login, preserving agent PATs."""
        if (
            not self._beta
            or actor.token_id != "bootstrap"
            or not actor.has_role(ActorRole.SYSTEM_ADMIN)
        ):
            self._error(ApiErrorCode.FORBIDDEN, "Local beta bootstrap required")
        now = self._clock.now()
        with governance.admin_write(
            self.store, actor.effective_actor_id, "recover_participant", actor_id, now
        ):
            target = self._user(actor_id)
            if target is None:
                self._error(ApiErrorCode.NOT_FOUND, "Unknown active account")
            self._check_beta_invite(target.roles, None)
            if target.admin_direction_ids:
                self._error(ApiErrorCode.FORBIDDEN, "Cannot recover an administrator")
            self._db.execute(
                "UPDATE api_tokens SET revoked_at=? WHERE actor_id=? "
                "AND scopes IS NULL AND revoked_at IS NULL",
                (now, actor_id),
            )
            _, raw = self._mint(actor_id, "Recovered", None, now + _BETA_MAX_TTL, now)
            return raw

    def list_tokens(self, *, actor: Actor) -> tuple[TokenMetadata, ...]:
        self.authorize(actor, AuthAction.MANAGE_TOKENS, now=self._clock.now())
        return self._tokens_for(actor.actor_id)

    def list_tokens_admin(
        self, *, actor: Actor, actor_id: str
    ) -> tuple[TokenMetadata, ...]:
        self.authorize(actor, AuthAction.CREATE_INVITE, now=self._clock.now())
        return self._tokens_for(actor_id)

    def _tokens_for(self, actor_id: str) -> tuple[TokenMetadata, ...]:
        with self.store.transaction(write=False):
            if not self._db.execute(
                "SELECT 1 FROM users WHERE actor_id=?", (actor_id,)
            ).fetchone():
                self._error(ApiErrorCode.NOT_FOUND, "Unknown user")
            rows = self._db.execute(
                "SELECT token_id,actor_id,label,scopes,expires_at,revoked_at,"
                "last_used_at,created_at FROM api_tokens "
                "WHERE actor_id=? ORDER BY rowid",
                (actor_id,),
            )
            return tuple(
                TokenMetadata(
                    row[0],
                    row[1],
                    row[2],
                    tuple(json.loads(row[3])) if row[3] is not None else None,
                    *row[4:],
                )
                for row in rows
            )

    def revoke_token(self, *, actor: Actor, token_id: str) -> None:
        now = self._clock.now()
        if token_id != actor.token_id:
            self.authorize(actor, AuthAction.MANAGE_TOKENS, now=now)
        with self.store.transaction():
            self._revoke(actor.actor_id, token_id, now)

    def _revoke(self, actor_id: str, token_id: str, now: float) -> None:
        result = self._db.execute(
            "UPDATE api_tokens SET revoked_at=coalesce(revoked_at,?) "
            "WHERE actor_id=? AND token_id=?",
            (now, actor_id, token_id),
        )
        if not result.rowcount:
            self._error(ApiErrorCode.NOT_FOUND, "Unknown token")
        if token_id == "bootstrap":
            self._error(ApiErrorCode.INVALID_TRANSITION, "Protected owner credential")
        self._check_admin_access(actor_id, now)

    def _check_admin_access(self, actor_id: str, now: float) -> None:
        """Roll back any change removing the final usable administrator login."""
        roles = self._db.execute(
            "SELECT roles FROM users WHERE actor_id=?", (actor_id,)
        ).fetchone()[0]
        if (
            ActorRole.SYSTEM_ADMIN in json.loads(roles)
            and not self._db.execute(
                """SELECT 1 FROM users JOIN api_tokens USING(actor_id)
               WHERE disabled_at IS NULL AND revoked_at IS NULL AND scopes IS NULL
               AND (expires_at IS NULL OR expires_at>?)
               AND 'SYSTEM_ADMIN' IN (SELECT value FROM json_each(users.roles))
               LIMIT 1""",
                (now,),
            ).fetchone()
        ):
            self._error(ApiErrorCode.INVALID_TRANSITION, "Last administrator login")

    def revoke_token_admin(self, *, actor: Actor, actor_id: str, token_id: str) -> None:
        now = self._clock.now()
        self.authorize(actor, AuthAction.CREATE_INVITE, now=now)
        with governance.admin_write(
            self.store,
            actor.effective_actor_id,
            "revoke_token",
            f"{actor_id}/{token_id}",
            now,
        ):
            self._revoke(actor_id, token_id, now)

    def revoke_invite(self, *, actor: Actor, invite_id: str) -> None:
        now = self._clock.now()
        self.authorize(actor, AuthAction.CREATE_INVITE, now=now)
        with governance.admin_write(
            self.store, actor.effective_actor_id, "revoke_invite", invite_id, now
        ):
            row = self._db.execute(
                "SELECT used_at,expires_at,revoked_at FROM invites WHERE invite_id=?",
                (invite_id,),
            ).fetchone()
            if row is None:
                self._error(ApiErrorCode.NOT_FOUND, "Unknown invitation")
            if row[2] is not None:
                return
            if row[0] is not None or row[1] <= now:
                self._error(
                    ApiErrorCode.INVALID_TRANSITION, "Invitation is not pending"
                )
            self._db.execute(
                "UPDATE invites SET revoked_at=? WHERE invite_id=?", (now, invite_id)
            )

    def overview_admin(self, *, actor: Actor, version: str) -> dict[str, object]:
        now = self._clock.now()
        self.authorize(actor, AuthAction.CREATE_INVITE, now=now)
        with self.store.transaction(write=False):
            return governance.overview(self.store, now, version)

    def disable_user(self, *, actor: Actor, target_actor_id: str) -> dict[str, object]:
        now = self._clock.now()
        self.authorize(actor, AuthAction.CREATE_INVITE, now=now)
        with governance.admin_write(
            self.store, actor.effective_actor_id, "disable_user", target_actor_id, now
        ):
            if target_actor_id in {actor.actor_id, actor.effective_actor_id}:
                self._error(ApiErrorCode.INVALID_TRANSITION, "Cannot disable yourself")
            row = self._db.execute(
                "SELECT disabled_at FROM users WHERE actor_id=?",
                (target_actor_id,),
            ).fetchone()
            if row is None:
                self._error(ApiErrorCode.NOT_FOUND, "Unknown user")
            if self._db.execute(
                "SELECT 1 FROM api_tokens WHERE actor_id=? AND token_id='bootstrap'",
                (target_actor_id,),
            ).fetchone():
                self._error(ApiErrorCode.INVALID_TRANSITION, "Protected owner account")
            disabled_at = float(row[0]) if row[0] is not None else float(now)
            if row[0] is None:
                self.store.set_actor_reputation(
                    target_actor_id, rep=0, created_at=now, now=now
                )
                self._db.execute(
                    "UPDATE users SET disabled_at=coalesce(disabled_at,?) "
                    "WHERE actor_id=?",
                    (disabled_at, target_actor_id),
                )
                self._db.execute(
                    "UPDATE api_tokens SET revoked_at=? "
                    "WHERE actor_id=? AND revoked_at IS NULL",
                    (now, target_actor_id),
                )
                self._check_admin_access(target_actor_id, now)
            return {"actor_id": target_actor_id, "disabled_at": disabled_at}

    def list_users_admin(
        self, *, actor: Actor, invited_by: str | None = None
    ) -> dict[str, object]:
        now = self._clock.now()
        self.authorize(actor, AuthAction.CREATE_INVITE, now=now)
        with self.store.transaction(write=False):
            invited_counts = {
                str(inviter): int(cnt)
                for inviter, cnt in self._db.execute(
                    "SELECT invited_by, COUNT(*) FROM users "
                    "WHERE invited_by IS NOT NULL GROUP BY invited_by"
                )
            }
            token_stats = {
                aid: (count, last_used)
                for aid, count, last_used in self._db.execute(
                    """SELECT actor_id,COUNT(*) FILTER (WHERE revoked_at IS NULL
                       AND (expires_at IS NULL OR expires_at>?)),MAX(last_used_at)
                       FROM api_tokens GROUP BY actor_id""",
                    (now,),
                )
            }
            if invited_by is not None:
                rows = self._db.execute(
                    "SELECT actor_id,display_name,roles,admin_direction_ids,"
                    "invited_by,created_at,disabled_at FROM users "
                    "WHERE invited_by=? ORDER BY created_at DESC, actor_id ASC",
                    (invited_by,),
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT actor_id,display_name,roles,admin_direction_ids,"
                    "invited_by,created_at,disabled_at FROM users "
                    "ORDER BY created_at DESC, actor_id ASC"
                ).fetchall()
            users = [
                {
                    "actor_id": str(actor_id),
                    "display_name": str(display_name),
                    "roles": sorted(json.loads(raw_roles)),
                    "admin_direction_ids": sorted(json.loads(raw_admin_dirs)),
                    "invited_by": str(inviter) if inviter is not None else None,
                    "invited_count": invited_counts.get(str(actor_id), 0),
                    "active_token_count": (
                        token_stats.get(actor_id, (0, None))[0]
                        if disabled_at is None
                        else 0
                    ),
                    "last_active_at": token_stats.get(actor_id, (0, None))[1],
                    "storage_bytes": governance.storage_bytes(self.store, actor_id),
                    "created_at": float(created_at),
                    "disabled_at": (
                        float(disabled_at) if disabled_at is not None else None
                    ),
                }
                for (
                    actor_id,
                    display_name,
                    raw_roles,
                    raw_admin_dirs,
                    inviter,
                    created_at,
                    disabled_at,
                ) in rows
            ]
            return {**governance.user_counts(self._db), "users": users}

    def list_invites_admin(
        self, *, actor: Actor, created_by: str | None = None
    ) -> dict[str, object]:
        now = self._clock.now()
        self.authorize(actor, AuthAction.CREATE_INVITE, now=now)
        with self.store.transaction(write=False):
            rows = self._db.execute(
                "SELECT label,roles,created_by,existing_actor_id,used_by_actor_id,"
                "expires_at,used_at,invite_id,created_at,revoked_at FROM invites "
                "WHERE (? IS NULL OR created_by=?) "
                "ORDER BY COALESCE(used_at, expires_at) DESC, rowid DESC",
                (created_by, created_by),
            )
            invites = [
                {
                    "invite_id": invite_id,
                    "created_at": created_at,
                    "revoked_at": revoked_at,
                    "label": str(label),
                    "roles": sorted(json.loads(raw_roles)),
                    "created_by": (
                        str(inv_created_by) if inv_created_by is not None else None
                    ),
                    "existing_actor_id": (
                        str(existing_actor_id)
                        if existing_actor_id is not None
                        else None
                    ),
                    "used_by_actor_id": (
                        str(used_by_actor_id) if used_by_actor_id is not None else None
                    ),
                    "expires_at": float(expires_at),
                    "used_at": float(used_at) if used_at is not None else None,
                    "status": (
                        "revoked"
                        if revoked_at is not None
                        else "used"
                        if used_at is not None
                        else ("expired" if float(expires_at) <= now else "active")
                    ),
                }
                for (
                    label,
                    raw_roles,
                    inv_created_by,
                    existing_actor_id,
                    used_by_actor_id,
                    expires_at,
                    used_at,
                    invite_id,
                    created_at,
                    revoked_at,
                ) in rows
            ]
            return {"invites": invites}
