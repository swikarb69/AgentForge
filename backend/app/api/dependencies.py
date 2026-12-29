"""Centralized authentication and repository authorization helpers for API routes."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, status

from backend.app.approval.exceptions import (
    IdentityVerificationError,
    RepositoryPermissionError,
)
from backend.app.approval.identity import RepositoryPermission, UserIdentity
from backend.app.core.config import settings
from backend.app.core.telemetry import record_auth_failure, record_authz_denial
from backend.app.review.models import redact_secrets


def has_actor_credentials(
    request: Request,
    *,
    authorization: str | None = None,
    x_actor_token: str | None = None,
) -> bool:
    """Return True if the request carries actor auth headers or a BFF session cookie."""
    return bool(
        getattr(request.state, "oidc_actor", None) is not None
        or authorization is not None
        or x_actor_token is not None
        or request.headers.get("authorization") is not None
        or request.headers.get("x-actor-token") is not None
        or request.cookies.get(settings.BFF_COOKIE_NAME)
    )


async def resolve_optional_route_actor(
    request: Request,
    *,
    authorization: str | None = None,
    x_actor_token: str | None = None,
    x_csrf_token: str | None = None,
    require_actor: bool | None = None,
    allow_non_oidc_api_key: bool = False,
) -> UserIdentity | None:
    """Resolve authenticated UserIdentity when required or credentials are supplied.

    When ``settings.is_auth_enforced`` is False and no actor credentials are
    present, returns ``None`` unless ``require_actor=True``.
    Shared ``X-API-Key`` NEVER qualifies as a user identity on repository-scoped
    endpoints.
    """
    from backend.app.api.routes.approval import approval_service
    from backend.app.api.routes.auth import resolve_authenticated_actor

    _ = approval_service  # imported for explicit dependency wiring clarity
    auth_hdr = (
        authorization
        if authorization is not None
        else request.headers.get("authorization")
    )
    actor_hdr = (
        x_actor_token
        if x_actor_token is not None
        else request.headers.get("x-actor-token")
    )
    csrf_hdr = (
        x_csrf_token
        if x_csrf_token is not None
        else request.headers.get("x-csrf-token")
    )

    creds_present = has_actor_credentials(
        request, authorization=auth_hdr, x_actor_token=actor_hdr
    )
    enforce = require_actor if require_actor is not None else settings.is_auth_enforced

    if (
        allow_non_oidc_api_key
        and not settings.OIDC_ENABLED
        and getattr(request.state, "api_key_authenticated", False)
        and getattr(request.state, "oidc_actor", None) is None
        and actor_hdr is None
        and not request.cookies.get(settings.BFF_COOKIE_NAME)
    ):
        return None

    if not creds_present and not enforce:
        return None

    try:
        return await resolve_authenticated_actor(
            request,
            authorization=auth_hdr,
            x_actor_token=actor_hdr,
            x_csrf_token=csrf_hdr,
            require_csrf_on_cookie_write=True,
        )
    except IdentityVerificationError:
        record_auth_failure()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required or invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None


def enforce_route_repo_permission(
    actor: UserIdentity | None,
    repository_ref: str,
    required_permission: RepositoryPermission,
    *,
    action_label: str,
) -> None:
    """Enforce centralized AuthorizationEngine permission for a repository ref."""
    if actor is None:
        return
    from backend.app.api.routes.approval import approval_service

    engine = approval_service.auth_engine
    try:
        if required_permission == RepositoryPermission.READ:
            engine.enforce_can_read_repository(actor, repository_ref)
        elif required_permission == RepositoryPermission.TRIAGE:
            engine.enforce_can_review_repository(actor, repository_ref)
        elif action_label == "execute_repository":
            engine.enforce_can_execute_repository(actor, repository_ref)
        elif required_permission == RepositoryPermission.WRITE:
            engine.enforce_can_write_repository(actor, repository_ref)
        else:
            engine.enforce_repository_permission(
                actor,
                repository_ref,
                required_permission,
                action_label=action_label,
            )
    except IdentityVerificationError:
        record_auth_failure()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required or invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except RepositoryPermissionError as err:
        record_authz_denial()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=redact_secrets(str(err)),
        ) from None


def can_read_route_repo(
    actor: UserIdentity | None,
    repository_ref: str | None,
) -> bool:
    """Return True if actor holds READ permission on repository_ref."""
    if actor is None:
        return True
    if not repository_ref or not repository_ref.strip():
        return False
    from backend.app.api.routes.approval import approval_service

    return approval_service.auth_engine.check_can_read_repository(
        actor, repository_ref
    ).allowed


def get_ownership_store() -> Any:
    """Return shared governance store backing persistent resource ownership."""
    from backend.app.api.routes.approval import approval_service

    return approval_service.governance_store


def enforce_linked_resource_access(
    actor: UserIdentity | None,
    *,
    resource_type: str,
    resource_id: str | None,
    in_memory_repos: list[str] | tuple[str, ...] | str | None = None,
) -> None:
    """Prevent cross-repository resource ID splicing (generation/execution/repair).

    Checks persistent SQLite resource ownership as well as in-memory service maps.
    Fails closed with HTTP 403 if the referenced resource belongs to a repository
    the actor is not authorized to read.
    """
    if actor is None or not resource_id or not resource_id.strip():
        return

    candidate_repos: list[str] = []
    if isinstance(in_memory_repos, str):
        if in_memory_repos.strip():
            candidate_repos.append(in_memory_repos.strip())
    elif isinstance(in_memory_repos, (list, tuple)):
        for r in in_memory_repos:
            if r and r.strip() and r.strip() not in candidate_repos:
                candidate_repos.append(r.strip())

    store = get_ownership_store()
    if store is not None:
        owned = store.get_resource_ownership(resource_type, resource_id.strip())
        if owned is not None:
            for ref in owned:
                if ref and ref.strip() and ref.strip() not in candidate_repos:
                    candidate_repos.append(ref.strip())

    for repo_ref in candidate_repos:
        if not can_read_route_repo(actor, repo_ref):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied or resource not found.",
            )


def enforce_hidden_resource_read(
    actor: UserIdentity | None,
    repository_ref: str | None,
    *,
    not_found_detail: str,
) -> None:
    """Enforce READ ACL on resource lookup without leaking hidden repo existence.

    When ``actor`` is present, both missing resources and unauthorized resources
    raise uniform HTTP 403 ``Access denied or resource not found.``.
    When unauthenticated in non-enforced dev mode, missing resources return 404.
    """
    if actor is None:
        if repository_ref is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=not_found_detail,
            )
        return

    if not can_read_route_repo(actor, repository_ref):
        if repository_ref and repository_ref.strip():
            from backend.app.api.routes.approval import approval_service

            approval_service.auth_engine._audit_denial(
                actor,
                f"Read denied for repository '{repository_ref}'.",
                action="read_repository",
                repository_id=repository_ref,
            )
        record_authz_denial()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied or resource not found.",
        )
