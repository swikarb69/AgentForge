"""API routes for repository analysis, search, and authorized directory listing."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from backend.app.api.dependencies import (
    enforce_route_repo_permission,
    resolve_optional_route_actor,
)
from backend.app.approval.identity import RepositoryPermission
from backend.app.repository.analyzer import RepositoryAnalyzer
from backend.app.repository.models import (
    AnalyzeRequest,
    AnalyzeResponse,
    SearchRequest,
    SearchResponse,
)

router = APIRouter(prefix="/api/v1/repositories", tags=["Repositories"])
_analyzer_instance = RepositoryAnalyzer()


class AuthorizedRepositoryEntry(BaseModel):
    """Repository permission summary exposed safely to an authenticated actor."""

    repository_id: str = Field(description="Authorized repository identifier")
    permissions: list[str] = Field(
        default_factory=list, description="Explicit ACL grants for this repository"
    )
    can_read: bool = Field(default=False)
    can_write: bool = Field(default=False)
    can_review: bool = Field(default=False)
    can_approve: bool = Field(default=False)
    can_release: bool = Field(default=False)


class AuthorizedRepositoryDirectoryResponse(BaseModel):
    """Repository directory listing scoped strictly to the authenticated actor."""

    repositories: list[AuthorizedRepositoryEntry] = Field(default_factory=list)
    has_wildcard_access: bool = Field(
        default=False,
        description="True only if actor holds explicit non-OIDC wildcard permissions",
    )


@router.get(
    "",
    response_model=AuthorizedRepositoryDirectoryResponse,
    summary="List Repositories Authorized for Authenticated Actor",
    status_code=status.HTTP_200_OK,
)
async def list_authorized_repositories(
    request: Request,
    repository_id: Annotated[str | None, Query()] = None,
) -> AuthorizedRepositoryDirectoryResponse:
    """Return repositories and capability flags permitted for the current actor."""
    from backend.app.api.routes.approval import approval_service

    actor = await resolve_optional_route_actor(request, require_actor=True)
    if actor is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required or invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    engine = approval_service.auth_engine
    if repository_id is not None:
        if not engine.check_can_read_repository(actor, repository_id).allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied or resource not found.",
            )
        candidate_ids = [repository_id.strip()]
    else:
        candidate_ids = sorted(
            repo for repo in actor.repository_permissions if repo != "*"
        )

    entries: list[AuthorizedRepositoryEntry] = []
    for repo_id in candidate_ids:
        if not engine.check_can_read_repository(actor, repo_id).allowed:
            continue
        raw_perms = sorted(
            {
                p.lower().strip()
                for p in (
                    actor.repository_permissions.get(repo_id, [])
                    + actor.repository_permissions.get("*", [])
                )
                if p and p.strip()
            }
        )
        entries.append(
            AuthorizedRepositoryEntry(
                repository_id=repo_id,
                permissions=raw_perms,
                can_read=True,
                can_write=engine.check_can_write_repository(actor, repo_id).allowed,
                can_review=engine.check_can_review_repository(actor, repo_id).allowed,
                can_approve=actor.has_repo_permission(
                    repo_id, RepositoryPermission.APPROVE
                ),
                can_release=actor.has_repo_permission(
                    repo_id, RepositoryPermission.RELEASE
                ),
            )
        )

    return AuthorizedRepositoryDirectoryResponse(
        repositories=entries,
        has_wildcard_access="*" in actor.repository_permissions,
    )


@router.post(
    "/analyze",
    response_model=AnalyzeResponse,
    summary="Analyze Repository",
    status_code=status.HTTP_200_OK,
)
async def analyze_repository(
    payload: AnalyzeRequest,
    request: Request,
) -> AnalyzeResponse:
    """Analyze target codebase path and return structured metadata summary."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.path,
        RepositoryPermission.WRITE,
        action_label="analyze_repository",
    )

    target_path = Path(payload.path)

    if not target_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository path does not exist: '{payload.path}'",
        )
    if not target_path.is_dir():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Target path is not a directory: '{payload.path}'",
        )

    try:
        info = _analyzer_instance.analyze(target_path)
        return AnalyzeResponse(
            repository_name=info.repository_name,
            root_path=info.root_path,
            total_files=info.total_files,
            total_source_files=info.total_source_files,
            total_test_files=info.total_test_files,
            language_counts=info.language_counts,
            files=info.files,
            symbols_count=len(info.symbols),
            chunks_count=len(info.chunks),
            parse_errors=info.parse_errors,
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Repository analysis failed: {err}",
        ) from err


@router.post(
    "/search",
    response_model=SearchResponse,
    summary="Search Repository Index",
    status_code=status.HTTP_200_OK,
)
async def search_repository(
    payload: SearchRequest,
    request: Request,
) -> SearchResponse:
    """Search indexed repository code chunks using deterministic keyword matching."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.READ,
        action_label="search_repository",
    )

    target_path = Path(payload.repository_path)

    if not target_path.exists() or not target_path.is_dir():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Valid repository path required: '{payload.repository_path}'",
        )

    # Trigger analysis first if index empty or different repo
    _analyzer_instance.analyze(target_path)
    results = _analyzer_instance.search(query=payload.query, limit=payload.limit)

    return SearchResponse(
        query=payload.query,
        total_matches=len(results),
        results=results,
    )
