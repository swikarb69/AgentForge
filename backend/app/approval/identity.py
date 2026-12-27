"""Identity abstraction and authentication providers for the approval subsystem."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, field_validator

from backend.app.approval.exceptions import (
    ApprovalValidationError,
    IdentityVerificationError,
)
from backend.app.approval.models import ApprovalRole
from backend.app.core.config import settings

if TYPE_CHECKING:
    import httpx

    from backend.app.approval.identity_store import SqliteIdentityStore
    from backend.app.approval.oidc import KeycloakOidcClient

logger = logging.getLogger(__name__)


class RepositoryPermission(StrEnum):
    """Standard repository-level permission privileges."""

    READ = "read"
    TRIAGE = "triage"
    WRITE = "write"
    APPROVE = "approve"
    RELEASE = "release"
    ADMIN = "admin"


# Permission hierarchy mapping: higher privileges encompass lower ones
PERMISSION_HIERARCHY: dict[str, set[str]] = {
    RepositoryPermission.ADMIN.value: {
        RepositoryPermission.ADMIN.value,
        RepositoryPermission.RELEASE.value,
        RepositoryPermission.APPROVE.value,
        RepositoryPermission.WRITE.value,
        RepositoryPermission.TRIAGE.value,
        RepositoryPermission.READ.value,
    },
    RepositoryPermission.RELEASE.value: {
        RepositoryPermission.RELEASE.value,
        RepositoryPermission.READ.value,
    },
    RepositoryPermission.APPROVE.value: {
        RepositoryPermission.APPROVE.value,
        RepositoryPermission.READ.value,
    },
    RepositoryPermission.WRITE.value: {
        RepositoryPermission.WRITE.value,
        RepositoryPermission.TRIAGE.value,
        RepositoryPermission.READ.value,
    },
    RepositoryPermission.TRIAGE.value: {
        RepositoryPermission.TRIAGE.value,
        RepositoryPermission.READ.value,
    },
    RepositoryPermission.READ.value: {
        RepositoryPermission.READ.value,
    },
}


class UserIdentity(BaseModel):
    """Authenticated human or service identity interacting with approvals."""

    actor_id: str = Field(description="Unique actor identifier")
    username: str = Field(description="System login or display handle")
    display_name: str = Field(description="Full human name or service title")
    email: str | None = Field(default=None, description="Contact email address")
    roles: list[ApprovalRole] = Field(
        default_factory=lambda: [ApprovalRole.REQUESTER],
        description="Assigned role classifications",
    )
    repository_permissions: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Repository-specific permission mappings",
    )
    is_authenticated: bool = Field(
        default=True, description="True if identity verification succeeded"
    )
    auth_provider: str = Field(
        default="local", description="Underlying authentication provider"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Supplementary identity metadata"
    )

    @field_validator("actor_id", "username")
    @classmethod
    def validate_non_empty(cls, value: str) -> str:
        """Ensure actor identifier and username are non-blank."""
        cleaned = value.strip()
        if not cleaned:
            raise ApprovalValidationError("Identifier must not be empty or blank")
        return cleaned

    def has_role(self, role: ApprovalRole) -> bool:
        """Check if user has specified role.

        External OIDC identities (e.g. Keycloak) NEVER receive implicit
        release/approval roles from ``ADMIN`` alone — least privilege applies.
        """
        if self.auth_provider != "keycloak" and ApprovalRole.ADMIN in self.roles:
            return True
        return role in self.roles

    def has_repo_permission(
        self, repository_id: str, required_permission: str | RepositoryPermission
    ) -> bool:
        """Verify repository-level permission with hierarchy support.

        External OIDC identities (including ``administrator``) NEVER bypass
        explicit per-repository permissions.
        """
        if self.auth_provider != "keycloak" and ApprovalRole.ADMIN in self.roles:
            return True

        req_perm = (
            required_permission.value
            if isinstance(required_permission, RepositoryPermission)
            else str(required_permission).lower().strip()
        )

        # Combine specific repo permissions with wildcard '*' permissions
        assigned = list(self.repository_permissions.get(repository_id, []))
        assigned.extend(self.repository_permissions.get("*", []))

        # Check direct or hierarchical inclusion
        for p in assigned:
            norm_p = p.lower().strip()
            if norm_p == req_perm:
                return True
            effective_perms = PERMISSION_HIERARCHY.get(norm_p, set())
            if req_perm in effective_perms:
                return True

        return False


class IdentityProvider(ABC):
    """Abstract interface for validating and resolving actor identities."""

    @abstractmethod
    async def authenticate(self, credentials_or_token: str) -> UserIdentity:
        """Authenticate supplied token or credentials and return identity."""

    @abstractmethod
    async def get_identity(self, actor_id: str) -> UserIdentity | None:
        """Look up user identity by unique actor ID."""


class LocalTestIdentityProvider(IdentityProvider):
    """Deterministic local and test identity provider.

    Used for local development, automated testing, and developer CLI workflows.
    Maintains an in-memory directory of mock and custom registered users.
    """

    def __init__(self, populate_defaults: bool = True) -> None:
        if settings.is_production:
            raise IdentityVerificationError(
                "LocalTestIdentityProvider is forbidden in production environments."
            )
        self._users: dict[str, UserIdentity] = {}
        self._tokens: dict[str, str] = {}
        if populate_defaults:
            self._seed_default_users()

    def _seed_default_users(self) -> None:
        """Seed default identities for testing and development."""
        defaults = [
            UserIdentity(
                actor_id="admin_user",
                username="admin",
                display_name="System Administrator",
                email="admin@agentforge.local",
                roles=[ApprovalRole.ADMIN],
                repository_permissions={"*": [RepositoryPermission.ADMIN.value]},
                auth_provider="local_test",
            ),
            UserIdentity(
                actor_id="lead_approver",
                username="approver_lead",
                display_name="Lead Approver",
                email="lead.approver@agentforge.local",
                roles=[ApprovalRole.APPROVER],
                repository_permissions={
                    "*": [
                        RepositoryPermission.APPROVE.value,
                        RepositoryPermission.READ.value,
                    ]
                },
                auth_provider="local_test",
            ),
            UserIdentity(
                actor_id="secondary_approver",
                username="approver_sec",
                display_name="Secondary Approver",
                email="secondary.approver@agentforge.local",
                roles=[ApprovalRole.APPROVER],
                repository_permissions={
                    "*": [
                        RepositoryPermission.APPROVE.value,
                        RepositoryPermission.READ.value,
                    ]
                },
                auth_provider="local_test",
            ),
            UserIdentity(
                actor_id="peer_reviewer",
                username="reviewer_1",
                display_name="Code Reviewer",
                email="reviewer@agentforge.local",
                roles=[ApprovalRole.REVIEWER],
                repository_permissions={
                    "*": [
                        RepositoryPermission.WRITE.value,
                        RepositoryPermission.READ.value,
                    ]
                },
                auth_provider="local_test",
            ),
            UserIdentity(
                actor_id="release_engineer",
                username="rel_ops",
                display_name="Release Operations Engineer",
                email="release.ops@agentforge.local",
                roles=[ApprovalRole.RELEASE_OPERATOR],
                repository_permissions={
                    "*": [
                        RepositoryPermission.RELEASE.value,
                        RepositoryPermission.READ.value,
                    ]
                },
                auth_provider="local_test",
            ),
            UserIdentity(
                actor_id="agent_coder",
                username="bot_coder",
                display_name="AgentForge Coding Agent",
                email="agent.coder@agentforge.internal",
                roles=[ApprovalRole.REQUESTER],
                repository_permissions={
                    "*": [
                        RepositoryPermission.WRITE.value,
                        RepositoryPermission.READ.value,
                    ]
                },
                auth_provider="local_test",
            ),
        ]
        for u in defaults:
            self.register_user(u, token=f"mock_token_{u.username}")

    def register_user(self, identity: UserIdentity, token: str | None = None) -> None:
        """Register a user identity and optional mock authentication token."""
        self._users[identity.actor_id] = identity
        if token:
            self._tokens[token] = identity.actor_id

    async def authenticate(self, credentials_or_token: str) -> UserIdentity:
        """Validate a mock token or user ID and return identity."""
        if settings.is_production:
            raise IdentityVerificationError(
                "LocalTestIdentityProvider is forbidden in production environments."
            )
        cleaned = credentials_or_token.strip()
        if not cleaned:
            raise IdentityVerificationError("Empty token or credentials supplied")

        # Check token mapping
        if cleaned in self._tokens:
            actor_id = self._tokens[cleaned]
            return self._users[actor_id]

        # Check direct actor_id lookup in local test environment
        if cleaned in self._users:
            return self._users[cleaned]

        raise IdentityVerificationError(
            "Invalid credentials or unknown actor in local identity "
            f"directory: '{cleaned}'"
        )

    async def get_identity(self, actor_id: str) -> UserIdentity | None:
        """Retrieve user identity by actor ID."""
        return self._users.get(actor_id)


class ProductionIdentityProvider(IdentityProvider):
    """Keycloak OIDC production identity provider with fail-closed behavior.

    When OIDC is not explicitly configured, refuses all authentication and
    directory requests cleanly (fail-closed). When configured with Keycloak
    OIDC issuer and audience settings, verifies JWT access tokens against
    Keycloak JWKS, maps ``(issuer, subject)`` to durable internal ``actor_id``
    records, enforces disabled-account status, applies least-privilege role
    mapping, and records security audit events without logging secrets.
    """

    def __init__(
        self,
        *,
        issuer_url: str | None = None,
        audience: str | None = None,
        discovery_url: str | None = None,
        jwks_uri: str | None = None,
        allowed_algorithms: list[str] | None = None,
        allowed_azp: list[str] | None = None,
        jwks_cache_ttl_seconds: int | None = None,
        jwks_refresh_min_interval_seconds: int | None = None,
        http_timeout_seconds: float | None = None,
        clock_skew_seconds: int | None = None,
        require_https: bool | None = None,
        require_email_verified: bool | None = None,
        auto_provision_users: bool | None = None,
        http_client: httpx.AsyncClient | None = None,
        identity_store: SqliteIdentityStore | None = None,
        oidc_client: KeycloakOidcClient | None = None,
    ) -> None:
        from backend.app.approval.identity_store import SqliteIdentityStore
        from backend.app.approval.oidc import KeycloakOidcClient

        explicit_cfg = issuer_url is not None or oidc_client is not None
        oidc_active = explicit_cfg or settings.OIDC_ENABLED

        resolved_issuer = (
            issuer_url if issuer_url is not None else settings.OIDC_ISSUER_URL
        )
        resolved_audience = audience if audience is not None else settings.OIDC_AUDIENCE

        self._identity_store: SqliteIdentityStore | None = identity_store
        self._oidc_client: KeycloakOidcClient | None = oidc_client
        self._auto_provision = (
            auto_provision_users
            if auto_provision_users is not None
            else settings.OIDC_AUTO_PROVISION_USERS
        )
        self._is_configured = False
        self._config_error: str | None = None

        if not oidc_active:
            self._config_error = (
                "Production identity provider is explicitly unconfigured. "
                "Deployments must configure an authentic identity boundary "
                "(such as Keycloak OIDC) before running."
            )
            return

        if not resolved_issuer or not resolved_issuer.strip():
            self._config_error = (
                "Production identity provider is explicitly unconfigured: "
                "OIDC_ISSUER_URL is missing."
            )
            return

        if not resolved_audience or not resolved_audience.strip():
            self._config_error = (
                "Production identity provider is explicitly unconfigured: "
                "OIDC_AUDIENCE is missing."
            )
            return

        if self._oidc_client is None:
            resolved_require_https = (
                require_https
                if require_https is not None
                else (settings.is_production or not settings.OIDC_ALLOW_INSECURE_HTTP)
            )
            self._oidc_client = KeycloakOidcClient(
                issuer_url=resolved_issuer,
                audience=resolved_audience,
                discovery_url=(
                    discovery_url
                    if discovery_url is not None
                    else settings.OIDC_DISCOVERY_URL
                ),
                jwks_uri=(jwks_uri if jwks_uri is not None else settings.OIDC_JWKS_URI),
                allowed_algorithms=(
                    allowed_algorithms
                    if allowed_algorithms is not None
                    else settings.OIDC_ALLOWED_ALGORITHMS
                ),
                allowed_azp=(
                    allowed_azp
                    if allowed_azp is not None
                    else settings.OIDC_ALLOWED_AZP
                ),
                jwks_cache_ttl_seconds=(
                    jwks_cache_ttl_seconds
                    if jwks_cache_ttl_seconds is not None
                    else settings.OIDC_JWKS_CACHE_TTL_SECONDS
                ),
                jwks_refresh_min_interval_seconds=(
                    jwks_refresh_min_interval_seconds
                    if jwks_refresh_min_interval_seconds is not None
                    else settings.OIDC_JWKS_REFRESH_MIN_INTERVAL_SECONDS
                ),
                http_timeout_seconds=(
                    http_timeout_seconds
                    if http_timeout_seconds is not None
                    else settings.OIDC_HTTP_TIMEOUT_SECONDS
                ),
                clock_skew_seconds=(
                    clock_skew_seconds
                    if clock_skew_seconds is not None
                    else settings.OIDC_CLOCK_SKEW_SECONDS
                ),
                require_https=resolved_require_https,
                require_email_verified=(
                    require_email_verified
                    if require_email_verified is not None
                    else settings.OIDC_REQUIRE_EMAIL_VERIFIED
                ),
                http_client=http_client,
            )

        if self._identity_store is None:
            self._identity_store = SqliteIdentityStore()

        self._is_configured = True

    @property
    def is_configured(self) -> bool:
        """True if OIDC discovery/JWKS and identity store are ready."""
        return self._is_configured

    @property
    def identity_store(self) -> SqliteIdentityStore:
        """Return backing identity store, raising fail-closed error if unconfigured."""
        if not self._is_configured or self._identity_store is None:
            raise IdentityVerificationError(
                "Production identity directory is unconfigured."
            )
        return self._identity_store

    @property
    def oidc_client(self) -> KeycloakOidcClient:
        """Return configured OIDC client, raising fail-closed error if unconfigured."""
        if not self._is_configured or self._oidc_client is None:
            raise IdentityVerificationError(
                self._config_error
                or "Production identity provider is explicitly unconfigured."
            )
        return self._oidc_client

    async def authenticate(self, credentials_or_token: str) -> UserIdentity:
        """Verify Keycloak JWT access token and map ``(issuer, subject)`` to user."""
        if (
            not self._is_configured
            or self._oidc_client is None
            or self._identity_store is None
        ):
            raise IdentityVerificationError(
                self._config_error
                or "Production identity provider is explicitly unconfigured."
            )

        try:
            claims = await self._oidc_client.verify_access_token(credentials_or_token)
        except IdentityVerificationError as err:
            reason_text = str(err)
            is_outage = "unavailable" in reason_text.lower()
            try:
                self._identity_store.record_audit_event(
                    event_type="idp_outage" if is_outage else "token_rejected",
                    actor_id="anonymous",
                    issuer=self._oidc_client.issuer_url,
                    outcome="failure",
                    reason=reason_text,
                )
            except Exception:
                # Audit persistence issues must never downgrade or swallow rejection
                logger.debug(
                    "Audit persistence failed during token rejection.", exc_info=True
                )
            raise

        try:
            stored = self._identity_store.resolve_or_provision_oidc_identity(
                issuer=claims.issuer,
                subject=claims.subject,
                username=claims.username,
                display_name=claims.display_name,
                email=claims.email,
                email_verified=claims.email_verified,
                auto_provision=self._auto_provision,
            )
        except IdentityVerificationError as err:
            try:
                self._identity_store.record_audit_event(
                    event_type="auth_failed",
                    actor_id="unknown",
                    issuer=claims.issuer,
                    subject=claims.subject,
                    outcome="failure",
                    reason=str(err),
                )
            except Exception:
                logger.debug(
                    "Audit persistence failed during auth failure.", exc_info=True
                )
            raise

        # Merge stored explicit internal roles with least-privilege mapped token roles
        combined_roles = list(stored.roles)
        for r in claims.roles:
            if r not in combined_roles:
                combined_roles.append(r)

        identity = UserIdentity(
            actor_id=stored.actor_id,
            username=stored.username,
            display_name=stored.display_name,
            email=stored.email,
            roles=combined_roles,
            repository_permissions=stored.repository_permissions,
            is_authenticated=not stored.is_disabled,
            auth_provider="keycloak",
            metadata={
                "issuer": claims.issuer,
                "subject": claims.subject,
                "azp": claims.azp,
                "email_verified": claims.email_verified,
                "token_id": claims.token_id,
            },
        )

        self._identity_store.record_audit_event(
            event_type="auth_succeeded",
            actor_id=identity.actor_id,
            issuer=claims.issuer,
            subject=claims.subject,
            outcome="success",
            reason="Keycloak OIDC JWT authenticated.",
            metadata={"azp": claims.azp},
        )
        return identity

    async def get_identity(self, actor_id: str) -> UserIdentity | None:
        """Retrieve persisted internal user identity by ``actor_id``."""
        if not self._is_configured or self._identity_store is None:
            raise IdentityVerificationError(
                "Production identity directory is unconfigured."
            )
        stored = self._identity_store.get_user(actor_id)
        if stored is None:
            return None
        return UserIdentity(
            actor_id=stored.actor_id,
            username=stored.username,
            display_name=stored.display_name,
            email=stored.email,
            roles=stored.roles,
            repository_permissions=stored.repository_permissions,
            is_authenticated=not stored.is_disabled,
            auth_provider="keycloak",
            metadata={"email_verified": stored.email_verified},
        )
