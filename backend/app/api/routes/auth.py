"""OpenID Connect BFF session, identity mapping, and account lifecycle routes.

Implements Backend-for-Frontend (BFF) OIDC Authorization Code + PKCE S256
endpoints so browser clients rely solely on HttpOnly, SameSite, Secure cookies
and CSRF protection without persisting OAuth tokens in browser storage:
- ``GET /api/v1/auth/login`` — initiates PKCE S256 flow with bound state cookie
- ``GET /api/v1/auth/callback`` — verifies state, exchanges code, validates ID
  and access tokens, creates opaque HttpOnly server session
- ``POST /api/v1/auth/logout`` — validates CSRF + origin, revokes server
  session, clears cookies, and emits OIDC logout URL
- ``GET /api/v1/auth/session`` / ``GET /api/v1/auth/me`` — returns authenticated
  actor metadata (never tokens or secrets)
- ``POST /api/v1/auth/identities/link`` / ``unlink`` — ADMIN-only external
  ``(issuer, subject)`` identity linking/unlinking with audit events
- ``POST /api/v1/auth/users/{actor_id}/disable`` / ``permissions`` — ADMIN-only
  account disablement and explicit per-repository ACL grants
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from typing import Annotated, Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from backend.app.api.routes import approval as approval_routes
from backend.app.approval.exceptions import (
    ApprovalValidationError,
    IdentityVerificationError,
    UnauthorizedApproverError,
)
from backend.app.approval.identity import (
    ProductionIdentityProvider,
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.identity_store import (
    ExternalIdentityLink,
    IdentityAuditRecord,
    SqliteIdentityStore,
    StoredUserRecord,
)
from backend.app.approval.models import ApprovalRole
from backend.app.core.config import settings
from backend.app.review.models import redact_secrets

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])


def validate_safe_redirect_path(
    redirect_path: str | None,
    *,
    default: str = "/",
) -> str:
    """Validate post-login redirect target to prevent Open Redirect attacks.

    Accepts strictly relative application paths starting with ``/`` (never
    protocol-relative ``//``, backslash ``\\``, scheme URLs, or ``..`` segments).
    """
    if redirect_path is None:
        return default
    candidate = redirect_path.strip()
    if not candidate:
        return default
    if any(ch in candidate for ch in ("\r", "\n", "\x00", "\\", "@")):
        raise ApprovalValidationError("Unsafe redirect target rejected.")
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        raise ApprovalValidationError(
            "Absolute external redirect targets are prohibited."
        )
    if not candidate.startswith("/") or candidate.startswith("//"):
        raise ApprovalValidationError(
            "Redirect target must be a relative same-origin path."
        )
    if ".." in parsed.path.split("/"):
        raise ApprovalValidationError("Path traversal in redirect target rejected.")
    return candidate


def _pkce_s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _get_production_provider() -> ProductionIdentityProvider:
    service = approval_routes.approval_service
    provider = service.identity_provider
    if isinstance(provider, ProductionIdentityProvider):
        if not provider.is_configured:
            raise IdentityVerificationError(
                "Keycloak OIDC identity provider is not configured."
            )
        return provider
    raise IdentityVerificationError(
        "OIDC endpoints require ProductionIdentityProvider to be active."
    )


def _get_identity_store() -> SqliteIdentityStore:
    return approval_routes.approval_service.identity_store


_LOCAL_DEV_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})


def _resolve_trusted_public_base_url(request: Request) -> str:
    """Return the canonical configured public base URL without trusting Host headers."""
    configured = (settings.APP_PUBLIC_BASE_URL or "").strip().rstrip("/")
    if configured:
        parsed = urlparse(configured)
        scheme = parsed.scheme.lower()
        if (
            scheme not in ("http", "https")
            or (settings.is_production and scheme != "https")
            or not parsed.netloc
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Server OIDC public base URL configuration is invalid.",
            )
        return f"{scheme}://{parsed.netloc}"

    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="APP_PUBLIC_BASE_URL must be configured for OIDC in production.",
        )

    req_host = (request.url.hostname or "").lower()
    if req_host not in _LOCAL_DEV_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Untrusted request Host header; configure APP_PUBLIC_BASE_URL.",
        )
    return str(request.base_url).rstrip("/")


def _resolve_oidc_callback_url(request: Request) -> str:
    """Return canonical OIDC callback redirect_uri from trusted configuration."""
    explicit = (settings.OIDC_REDIRECT_URI or "").strip()
    if explicit:
        parsed = urlparse(explicit)
        scheme = parsed.scheme.lower()
        if (
            scheme not in ("http", "https")
            or (settings.is_production and scheme != "https")
            or not parsed.netloc
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "\\" in parsed.path
            or ".." in parsed.path.split("/")
            or not parsed.path.startswith("/")
        ):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Server OIDC redirect URI configuration is invalid.",
            )
        return explicit

    configured_base = (settings.APP_PUBLIC_BASE_URL or "").strip()
    if configured_base:
        base_url = _resolve_trusted_public_base_url(request)
        return f"{base_url}{settings.API_V1_STR.rstrip('/')}/auth/callback"

    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "APP_PUBLIC_BASE_URL or OIDC_REDIRECT_URI must be configured "
                "in production."
            ),
        )

    _resolve_trusted_public_base_url(request)
    return str(request.url_for("oidc_callback"))


def _validate_request_origin(request: Request) -> None:
    """Enforce strict Origin header validation when an Origin header is supplied."""
    if "origin" not in request.headers:
        return
    raw_origin = (request.headers.get("origin") or "").strip()
    parsed_origin = urlparse(raw_origin)
    scheme = parsed_origin.scheme.lower()
    netloc = parsed_origin.netloc.lower()
    cleaned_origin = (
        f"{scheme}://{netloc}" if scheme in ("http", "https") and netloc else ""
    )
    if (
        not raw_origin
        or not cleaned_origin
        or parsed_origin.path not in ("", "/")
        or parsed_origin.params
        or parsed_origin.query
        or parsed_origin.fragment
        or parsed_origin.username is not None
        or parsed_origin.password is not None
        or raw_origin.rstrip("/").lower() != cleaned_origin
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Origin header rejected by CSRF policy.",
        )

    allowed: set[str] = set()
    for candidate in settings.CORS_ORIGINS:
        c_raw = candidate.strip()
        if not c_raw or c_raw == "*":
            continue
        p = urlparse(c_raw)
        if p.scheme and p.netloc:
            allowed.add(f"{p.scheme.lower()}://{p.netloc.lower()}")
    configured_base = (settings.APP_PUBLIC_BASE_URL or "").strip().rstrip("/")
    if configured_base:
        parsed_base = urlparse(configured_base)
        if parsed_base.scheme and parsed_base.netloc:
            allowed.add(f"{parsed_base.scheme.lower()}://{parsed_base.netloc.lower()}")
    elif not settings.is_production:
        req_host = (request.url.hostname or "").lower()
        if req_host in _LOCAL_DEV_HOSTS:
            parsed_req = urlparse(str(request.base_url).rstrip("/"))
            if parsed_req.scheme and parsed_req.netloc:
                allowed.add(
                    f"{parsed_req.scheme.lower()}://{parsed_req.netloc.lower()}"
                )
    if cleaned_origin not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Origin header rejected by CSRF policy.",
        )


def _validate_csrf_and_origin(
    request: Request,
    *,
    expected_csrf: str | None,
    x_csrf_token: str | None,
) -> None:
    """Enforce CSRF double-submit token and strict Origin check for cookie requests."""
    _validate_request_origin(request)
    if not expected_csrf or not x_csrf_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing CSRF validation token.",
        )
    if not hmac.compare_digest(expected_csrf, x_csrf_token.strip()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF validation token.",
        )


async def resolve_authenticated_actor(
    request: Request,
    authorization: str | None = None,
    x_actor_token: str | None = None,
    x_csrf_token: str | None = None,
    require_csrf_on_cookie_write: bool = True,
) -> UserIdentity:
    """Authenticate an actor from Bearer JWT, X-Actor-Token, or BFF session cookie.

    Never trusts caller-supplied actor IDs, ``X-User-ID`` headers, or
    ``actor_token`` query parameters.
    """
    if getattr(request.state, "oidc_actor", None) is not None:
        actor: UserIdentity = request.state.oidc_actor
        return actor

    candidates: list[str] = []
    if authorization is not None:
        raw_auth = authorization.strip()
        if not raw_auth:
            raise IdentityVerificationError("Authorization header must not be blank.")
        parts = raw_auth.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise IdentityVerificationError(
                "Malformed Authorization header; expected 'Bearer <token>'."
            )
        candidates.append(parts[1].strip())

    if x_actor_token is not None:
        cleaned_header = x_actor_token.strip()
        if not cleaned_header:
            raise IdentityVerificationError("X-Actor-Token header must not be blank.")
        candidates.append(cleaned_header)

    if candidates:
        if len(set(candidates)) > 1:
            raise IdentityVerificationError(
                "Conflicting actor authentication credentials supplied."
            )
        return await approval_routes.approval_service.authenticate_actor(candidates[0])

    # Fallback to HttpOnly BFF server-side session cookie (if enabled)
    session_cookie = request.cookies.get(settings.BFF_COOKIE_NAME)
    if session_cookie and settings.BFF_SESSION_ENABLED:
        store = _get_identity_store()
        session = store.get_bff_session(session_cookie)
        if session is None:
            raise IdentityVerificationError("Session is invalid or has expired.")
        if require_csrf_on_cookie_write and request.method.upper() not in (
            "GET",
            "HEAD",
            "OPTIONS",
        ):
            _validate_csrf_and_origin(
                request,
                expected_csrf=session.csrf_token,
                x_csrf_token=x_csrf_token or request.headers.get("x-csrf-token"),
            )
        stored_user = store.get_user(session.actor_id)
        if stored_user is None or stored_user.is_disabled:
            raise IdentityVerificationError("Authenticated account is disabled.")
        combined_roles = list(stored_user.roles)
        for r in session.roles:
            if r not in combined_roles:
                combined_roles.append(r)
        return UserIdentity(
            actor_id=stored_user.actor_id,
            username=stored_user.username,
            display_name=stored_user.display_name,
            email=stored_user.email,
            roles=combined_roles,
            repository_permissions=stored_user.repository_permissions,
            is_authenticated=True,
            auth_provider="keycloak",
            metadata={"issuer": session.issuer, "subject": session.subject},
        )

    raise IdentityVerificationError("Actor authentication credentials are required.")


# ============================================================================
# Schemas
# ============================================================================


class AuthenticatedSessionResponse(BaseModel):
    """Safe authenticated session summary (contains no tokens or secrets)."""

    authenticated: bool
    actor_id: str
    username: str
    display_name: str
    email: str | None = None
    roles: list[ApprovalRole]
    repository_permissions: dict[str, list[str]]
    auth_provider: str
    csrf_required: bool = False


class LogoutResponse(BaseModel):
    """Logout confirmation with optional OIDC RP-initiated end-session URL."""

    logged_out: bool = True
    oidc_logout_url: str | None = None


class LinkExternalIdentityPayload(BaseModel):
    """Admin request to link a verified ``(issuer, subject)`` to a user."""

    target_actor_id: str
    issuer: str
    subject: str
    email: str | None = None
    email_verified: bool = False
    provider_name: str = "keycloak"


class UnlinkExternalIdentityPayload(BaseModel):
    """Admin request to unlink an external identity."""

    issuer: str
    subject: str
    reason: str = "Administrative unlink"


class DisableUserPayload(BaseModel):
    """Admin request to disable an AgentForge account."""

    reason: str = Field(min_length=1)


class GrantRepoPermissionPayload(BaseModel):
    """Admin request to explicitly grant repository permission to a user."""

    repository_id: str
    permission: RepositoryPermission


# ============================================================================
# BFF OIDC Routes
# ============================================================================


@router.get("/login", summary="Initiate Keycloak OIDC Authorization Code + PKCE login")
async def oidc_login(
    request: Request,
    next_path: Annotated[str | None, Query(alias="next")] = None,
) -> RedirectResponse:
    """Start OIDC Authorization Code Flow with PKCE S256 and bound state cookie."""
    try:
        provider = _get_production_provider()
        safe_next = validate_safe_redirect_path(
            next_path, default=settings.BFF_DEFAULT_REDIRECT_PATH
        )
        meta = await provider.oidc_client.get_discovery_metadata()
    except IdentityVerificationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OIDC identity provider is not configured or unavailable.",
        ) from None
    except ApprovalValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=redact_secrets(str(err)),
        ) from None

    if not meta.authorization_endpoint:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OIDC provider authorization_endpoint is missing.",
        )

    callback_url = _resolve_oidc_callback_url(request)

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = _pkce_s256_challenge(code_verifier)
    binding_secret = secrets.token_urlsafe(32)

    store = _get_identity_store()
    store.create_auth_state(
        state=state,
        nonce=nonce,
        code_verifier=code_verifier,
        redirect_path=safe_next,
        client_binding_secret=binding_secret,
    )
    params = urlencode(
        {
            "response_type": "code",
            "client_id": settings.OIDC_WEB_CLIENT_ID,
            "redirect_uri": callback_url,
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    response = RedirectResponse(
        url=f"{meta.authorization_endpoint}?{params}",
        status_code=status.HTTP_302_FOUND,
    )
    response.set_cookie(
        key=settings.BFF_STATE_COOKIE_NAME,
        value=binding_secret,
        max_age=300,
        httponly=True,
        secure=settings.BFF_COOKIE_SECURE,
        samesite="lax",
        path="/api/v1/auth",
    )
    return response


@router.get("/callback", name="oidc_callback", summary="Complete Keycloak OIDC login")
async def oidc_callback(
    request: Request,
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Validate OIDC callback state, exchange code via PKCE, and create BFF session."""
    store = _get_identity_store()
    if error:
        store.record_audit_event(
            event_type="auth_failed",
            actor_id="anonymous",
            outcome="failure",
            reason="Keycloak authorization callback returned an error.",
            metadata={"oidc_error": error},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication failed at identity provider.",
        )

    if not code or not code.strip() or not state or not state.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing authorization code or state parameter.",
        )

    binding_cookie = request.cookies.get(settings.BFF_STATE_COOKIE_NAME, "")
    try:
        provider = _get_production_provider()
        auth_state = store.consume_auth_state(
            state=state,
            client_binding_secret=binding_cookie,
        )
        callback_url = _resolve_oidc_callback_url(request)
        client_secret = (
            settings.OIDC_WEB_CLIENT_SECRET.get_secret_value()
            if settings.OIDC_WEB_CLIENT_SECRET
            else None
        )
        token_response = await provider.oidc_client.exchange_authorization_code(
            code=code.strip(),
            redirect_uri=callback_url,
            code_verifier=auth_state.code_verifier,
            client_id=settings.OIDC_WEB_CLIENT_ID,
            client_secret=client_secret,
        )
        raw_id_token = str(token_response.get("id_token") or "")
        raw_access_token = str(token_response.get("access_token") or "")
        if not raw_id_token or not raw_access_token:
            raise IdentityVerificationError(
                "Token response missing id_token or access_token."
            )

        id_claims = await provider.oidc_client.verify_id_token_for_login(
            raw_id_token,
            expected_nonce=auth_state.nonce,
            client_id=settings.OIDC_WEB_CLIENT_ID,
        )
        actor = await provider.authenticate(raw_access_token)
        if str(id_claims.get("sub") or "") != str(actor.metadata.get("subject") or ""):
            raise IdentityVerificationError(
                "Subject mismatch between OIDC ID token and access token."
            )
    except IdentityVerificationError:
        store.record_audit_event(
            event_type="auth_failed",
            actor_id="anonymous",
            outcome="failure",
            reason="OIDC callback verification failed.",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="OIDC authentication verification failed.",
        ) from None

    session_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    store.create_bff_session(
        session_token=session_token,
        actor_id=actor.actor_id,
        issuer=str(actor.metadata.get("issuer") or provider.oidc_client.issuer_url),
        subject=str(actor.metadata.get("subject") or actor.actor_id),
        username=actor.username,
        display_name=actor.display_name,
        email=actor.email,
        roles=actor.roles,
        csrf_token=csrf_token,
        ttl_seconds=settings.BFF_SESSION_TTL_SECONDS,
    )

    safe_target = validate_safe_redirect_path(
        auth_state.redirect_path, default=settings.BFF_DEFAULT_REDIRECT_PATH
    )
    response = RedirectResponse(url=safe_target, status_code=status.HTTP_302_FOUND)
    response.delete_cookie(settings.BFF_STATE_COOKIE_NAME, path="/api/v1/auth")
    response.set_cookie(
        key=settings.BFF_COOKIE_NAME,
        value=session_token,
        max_age=settings.BFF_SESSION_TTL_SECONDS,
        httponly=True,
        secure=settings.BFF_COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=settings.BFF_CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=settings.BFF_SESSION_TTL_SECONDS,
        httponly=False,
        secure=settings.BFF_COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return response


@router.get(
    "/session",
    response_model=AuthenticatedSessionResponse,
    summary="Inspect current authenticated session",
)
@router.get(
    "/me",
    response_model=AuthenticatedSessionResponse,
    summary="Inspect authenticated user profile and permissions",
)
async def get_authenticated_session(
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> AuthenticatedSessionResponse:
    """Return current authenticated user identity without exposing tokens."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            require_csrf_on_cookie_write=False,
        )
    except IdentityVerificationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required or invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    using_cookie = (
        authorization is None
        and x_actor_token is None
        and bool(request.cookies.get(settings.BFF_COOKIE_NAME))
    )
    return AuthenticatedSessionResponse(
        authenticated=actor.is_authenticated,
        actor_id=actor.actor_id,
        username=actor.username,
        display_name=actor.display_name,
        email=actor.email,
        roles=actor.roles,
        repository_permissions=actor.repository_permissions,
        auth_provider=actor.auth_provider,
        csrf_required=using_cookie,
    )


@router.post(
    "/logout",
    response_model=LogoutResponse,
    summary="Terminate BFF session and emit OIDC logout metadata",
)
async def oidc_logout(
    request: Request,
    response: Response,
    post_logout_redirect_path: Annotated[str | None, Query()] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> LogoutResponse:
    """Revoke server-side session, clear auth cookies, and record logout audit."""
    _validate_request_origin(request)

    store = _get_identity_store()
    session_cookie = request.cookies.get(settings.BFF_COOKIE_NAME)
    terminated_session = False
    actor_id: str | None = None
    issuer: str | None = None
    subject: str | None = None

    if session_cookie:
        existing = store.get_bff_session(session_cookie)
        if existing is not None:
            _validate_csrf_and_origin(
                request,
                expected_csrf=existing.csrf_token,
                x_csrf_token=x_csrf_token,
            )
            actor_id = existing.actor_id
            issuer = existing.issuer
            subject = existing.subject
            terminated_session = True
            store.delete_bff_session(session_cookie)

    response.delete_cookie(settings.BFF_COOKIE_NAME, path="/")
    response.delete_cookie(settings.BFF_CSRF_COOKIE_NAME, path="/")
    response.delete_cookie(settings.BFF_STATE_COOKIE_NAME, path="/api/v1/auth")

    if terminated_session and actor_id is not None:
        store.record_audit_event(
            event_type="logout",
            actor_id=actor_id,
            issuer=issuer,
            subject=subject,
            outcome="success",
            reason="User session terminated.",
        )

    logout_url: str | None = None
    try:
        provider = _get_production_provider()
        meta = await provider.oidc_client.get_discovery_metadata()
        if meta.end_session_endpoint:
            safe_rel = validate_safe_redirect_path(
                post_logout_redirect_path, default=settings.BFF_DEFAULT_REDIRECT_PATH
            )
            base_url = _resolve_trusted_public_base_url(request)
            params = urlencode(
                {
                    "client_id": settings.OIDC_WEB_CLIENT_ID,
                    "post_logout_redirect_uri": f"{base_url}{safe_rel}",
                }
            )
            logout_url = f"{meta.end_session_endpoint}?{params}"
    except Exception:
        logout_url = None

    return LogoutResponse(logged_out=True, oidc_logout_url=logout_url)


# ============================================================================
# Administrative Identity Linking & Account Lifecycle Endpoints
# ============================================================================


@router.post(
    "/identities/link",
    response_model=ExternalIdentityLink,
    summary="Explicitly link verified external (issuer, subject) to an internal user",
)
async def link_external_identity_endpoint(
    payload: LinkExternalIdentityPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> ExternalIdentityLink:
    """Explicitly link a verified external OIDC identity (ADMIN only)."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        store = _get_identity_store()
        return store.link_external_identity(
            actor,
            target_actor_id=payload.target_actor_id,
            issuer=payload.issuer,
            subject=payload.subject,
            provider_name=payload.provider_name,
            email=payload.email,
            email_verified=payload.email_verified,
        )
    except IdentityVerificationError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=redact_secrets(str(err)),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except UnauthorizedApproverError as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None
    except ApprovalValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=redact_secrets(str(err)),
        ) from None


@router.post(
    "/identities/unlink",
    summary="Unlink external (issuer, subject) from internal user",
)
async def unlink_external_identity_endpoint(
    payload: UnlinkExternalIdentityPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> dict[str, str]:
    """Deactivate an external OIDC identity link (ADMIN only)."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        _get_identity_store().unlink_external_identity(
            actor,
            issuer=payload.issuer,
            subject=payload.subject,
            reason=payload.reason,
        )
        return {"status": "unlinked"}
    except IdentityVerificationError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=redact_secrets(str(err)),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except UnauthorizedApproverError as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None
    except ApprovalValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=redact_secrets(str(err)),
        ) from None


@router.post(
    "/users/{actor_id}/disable",
    summary="Disable an AgentForge user account",
)
async def disable_user_endpoint(
    actor_id: str,
    payload: DisableUserPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> dict[str, Any]:
    """Disable an internal AgentForge account and revoke sessions (ADMIN only)."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        rec = _get_identity_store().disable_user(
            actor,
            target_actor_id=actor_id,
            reason=payload.reason,
        )
        return {"actor_id": rec.actor_id, "is_disabled": rec.is_disabled}
    except IdentityVerificationError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=redact_secrets(str(err)),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except UnauthorizedApproverError as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None
    except ApprovalValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=redact_secrets(str(err)),
        ) from None


@router.post(
    "/users/{actor_id}/permissions",
    summary="Grant explicit per-repository permission to an internal user",
)
async def grant_repo_permission_endpoint(
    actor_id: str,
    payload: GrantRepoPermissionPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> dict[str, Any]:
    """Grant explicit repository ACL entry for an internal actor (ADMIN only)."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        rec = _get_identity_store().grant_repository_permission(
            authorizing_actor=actor,
            target_actor_id=actor_id,
            repository_id=payload.repository_id,
            permission=payload.permission.value,
        )
        return {
            "actor_id": rec.actor_id,
            "repository_permissions": rec.repository_permissions,
        }
    except IdentityVerificationError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=redact_secrets(str(err)),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except UnauthorizedApproverError as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None
    except ApprovalValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=redact_secrets(str(err)),
        ) from None


@router.get(
    "/users",
    response_model=list[StoredUserRecord],
    summary="List internal AgentForge users (ADMIN only)",
)
async def list_directory_users(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> list[StoredUserRecord]:
    """List directory user records and repository grants (ADMIN only)."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            require_csrf_on_cookie_write=False,
        )
        return _get_identity_store().list_users(actor, limit=limit, offset=offset)
    except IdentityVerificationError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=redact_secrets(str(err)),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except UnauthorizedApproverError as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None


@router.get(
    "/audit",
    response_model=list[IdentityAuditRecord],
    summary="List identity and authentication audit events (ADMIN only)",
)
async def list_identity_audit_events(
    request: Request,
    actor_id: Annotated[str | None, Query()] = None,
    event_type: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> list[IdentityAuditRecord]:
    """Retrieve sanitized chronological identity audit events (ADMIN only)."""
    try:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            require_csrf_on_cookie_write=False,
        )
        if ApprovalRole.ADMIN not in actor.roles:
            raise UnauthorizedApproverError(
                "Only an authenticated ADMIN may inspect identity audit logs."
            )
        events = _get_identity_store().list_audit_events(
            actor_id=actor_id,
            event_type=event_type,
        )
        return events[-limit:]
    except IdentityVerificationError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=redact_secrets(str(err)),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except UnauthorizedApproverError as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None
