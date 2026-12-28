"""API endpoints for issue analysis and repository issue mapping."""

from fastapi import APIRouter, HTTPException, Request, status

from backend.app.api.dependencies import (
    enforce_route_repo_permission,
    resolve_optional_route_actor,
)
from backend.app.approval.identity import RepositoryPermission
from backend.app.issue.models import (
    AnalyzeIssueRequest,
    IssueAnalysis,
    IssueContext,
    IssueContextRequest,
)
from backend.app.issue.service import IssueContextBuilder

router = APIRouter(prefix="/api/v1/issues", tags=["Issues"])
context_builder = IssueContextBuilder()


@router.post(
    "/analyze",
    response_model=IssueAnalysis,
    summary="Analyze software issue text into structured requirements",
    status_code=status.HTTP_200_OK,
)
async def analyze_issue(
    payload: AnalyzeIssueRequest,
    request: Request,
) -> IssueAnalysis:
    """Analyze issue title and description into engineering requirements."""
    await resolve_optional_route_actor(request)
    try:
        return context_builder.analyze_issue(
            title=payload.title,
            description=payload.description,
            issue_id=payload.id,
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err


@router.post(
    "/context",
    response_model=IssueContext,
    summary="Map software issue to repository context and relevance matches",
    status_code=status.HTTP_200_OK,
)
async def get_issue_context(
    payload: IssueContextRequest,
    request: Request,
) -> IssueContext:
    """Map software issue to repository intelligence, symbols, and code chunks."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.READ,
        action_label="issue_context",
    )
    try:
        return context_builder.build_context(
            repository_path=payload.repository_path,
            title=payload.title,
            description=payload.description,
            issue_id=payload.id,
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to build issue context: {err!s}",
        ) from err
