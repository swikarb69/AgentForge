"""API routes for code review and quality assurance engine."""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from backend.app.api.dependencies import (
    can_read_route_repo,
    enforce_hidden_resource_read,
    enforce_linked_resource_access,
    enforce_route_repo_permission,
    get_ownership_store,
    resolve_optional_route_actor,
)
from backend.app.approval.identity import RepositoryPermission
from backend.app.review.exceptions import ReviewError
from backend.app.review.models import (
    FindingCategory,
    FindingSeverity,
    ReviewFinding,
    ReviewReport,
    ReviewRequest,
)
from backend.app.review.registry import get_default_registry
from backend.app.review.rules import ReviewRule
from backend.app.review.service import ReviewService

router = APIRouter(prefix="/api/v1/reviews", tags=["Review"])
review_service = ReviewService()


class MarkdownReportResponse(BaseModel):
    """Schema for formatted markdown review report response."""

    review_id: str = Field(description="Unique review session identifier")
    format: str = Field(default="markdown", description="Report format")
    content: str = Field(description="Formatted markdown review report text")


def _can_read_review_report(actor: Any, review_id: str) -> bool:
    repos = review_service.get_review_repositories(
        review_id, governance_store=get_ownership_store()
    )
    return bool(repos) and all(can_read_route_repo(actor, r) for r in repos)


def _enforce_review_read_access(actor: Any, review_id: str) -> ReviewReport:
    store = get_ownership_store()
    report = review_service.get_review(review_id, governance_store=store)
    repos = review_service.get_review_repositories(review_id, governance_store=store)
    if report is None:
        enforce_hidden_resource_read(
            actor,
            repos[0] if repos else None,
            not_found_detail=f"Review report '{review_id}' not found.",
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Review report '{review_id}' not found.",
        )
    if actor is not None and not _can_read_review_report(actor, review_id):
        enforce_hidden_resource_read(
            actor,
            report.repository_path,
            not_found_detail=f"Review report '{review_id}' not found.",
        )
    return report


@router.post(
    "/create",
    response_model=ReviewReport,
    summary="Execute comprehensive code review and return auditable report",
    status_code=status.HTTP_200_OK,
)
@router.post(
    "",
    response_model=ReviewReport,
    summary="Execute code review (alias)",
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def create_review(
    payload: ReviewRequest,
    request: Request,
) -> ReviewReport:
    """Execute static, security, architecture, and regression review on code."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.TRIAGE,
        action_label="review_repository",
    )
    if payload.repository_id and payload.repository_id.strip():
        enforce_route_repo_permission(
            actor,
            payload.repository_id,
            RepositoryPermission.TRIAGE,
            action_label="review_repository",
        )
    store = get_ownership_store()
    if actor is not None:
        if payload.generation_id:
            from backend.app.api.routes.generation import generation_service

            gen_repo = generation_service.get_generation_repository(
                payload.generation_id, governance_store=store
            )
            enforce_linked_resource_access(
                actor,
                resource_type="generation",
                resource_id=payload.generation_id,
                in_memory_repos=gen_repo,
            )
        if payload.execution_id:
            from backend.app.api.routes.execution import execution_service

            exec_repo = execution_service.get_execution_repository(
                payload.execution_id, governance_store=store
            )
            enforce_linked_resource_access(
                actor,
                resource_type="execution",
                resource_id=payload.execution_id,
                in_memory_repos=exec_repo,
            )
        if payload.repair_id:
            from backend.app.api.routes.debugging import debugging_service

            rep_repo = debugging_service.get_repair_repository(
                payload.repair_id, governance_store=store
            )
            enforce_linked_resource_access(
                actor,
                resource_type="repair",
                resource_id=payload.repair_id,
                in_memory_repos=rep_repo,
            )
    try:
        return await review_service.create_review(
            payload,
            owner_actor_id=actor.actor_id if actor is not None else None,
            governance_store=store,
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except ReviewError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Code review execution failed: {err!s}",
        ) from err


@router.get(
    "",
    response_model=list[ReviewReport],
    summary="List all stored review session reports",
    status_code=status.HTTP_200_OK,
)
async def list_reviews(request: Request) -> list[ReviewReport]:
    """Retrieve stored review reports authorized for the actor."""
    actor = await resolve_optional_route_actor(request)
    reports = review_service.list_reviews(governance_store=get_ownership_store())
    if actor is None:
        return reports
    return [r for r in reports if _can_read_review_report(actor, r.review_id)]


@router.get(
    "/rules",
    response_model=list[ReviewRule],
    summary="List all registered review rules in the catalog",
    status_code=status.HTTP_200_OK,
)
async def list_rules(
    request: Request,
    category: Annotated[
        FindingCategory | None,
        Query(description="Filter rules by finding category"),
    ] = None,
    severity: Annotated[
        FindingSeverity | None,
        Query(description="Filter rules by default severity"),
    ] = None,
) -> list[ReviewRule]:
    """Retrieve registered review rules with metadata and descriptions."""
    await resolve_optional_route_actor(request)
    registry = get_default_registry()
    rules = registry.list_rules()
    if category is not None:
        rules = [r for r in rules if r.category == category]
    if severity is not None:
        rules = [r for r in rules if r.severity == severity]
    return rules


@router.get(
    "/{review_id}",
    response_model=ReviewReport,
    summary="Get complete code review report by ID",
    status_code=status.HTTP_200_OK,
)
async def get_review(review_id: str, request: Request) -> ReviewReport:
    """Retrieve full review report and gating outcome by review ID."""
    actor = await resolve_optional_route_actor(request)
    return _enforce_review_read_access(actor, review_id)


@router.get(
    "/{review_id}/findings",
    response_model=list[ReviewFinding],
    summary="Get filtered review findings for a review run",
    status_code=status.HTTP_200_OK,
)
async def get_review_findings(
    review_id: str,
    request: Request,
    severity: Annotated[
        FindingSeverity | None,
        Query(description="Filter by finding severity"),
    ] = None,
    category: Annotated[
        FindingCategory | None,
        Query(description="Filter by finding category"),
    ] = None,
) -> list[ReviewFinding]:
    """Retrieve findings for a specific review with optional filtering."""
    actor = await resolve_optional_route_actor(request)
    report = _enforce_review_read_access(actor, review_id)
    findings = report.findings
    if severity is not None:
        findings = [f for f in findings if f.severity == severity]
    if category is not None:
        findings = [f for f in findings if f.category == category]
    return findings


@router.get(
    "/{review_id}/report",
    response_model=Any,
    summary="Get formatted review report (JSON or Markdown)",
    status_code=status.HTTP_200_OK,
)
async def get_formatted_report(
    review_id: str,
    request: Request,
    report_format: Annotated[
        str,
        Query(
            alias="format",
            description="Format of report output: 'json' or 'markdown'",
        ),
    ] = "json",
) -> Any:
    """Retrieve review report in JSON or Markdown format."""
    actor = await resolve_optional_route_actor(request)
    report = _enforce_review_read_access(actor, review_id)
    if report_format.lower() == "markdown":
        markdown_text = review_service.format_markdown_report(report)
        return MarkdownReportResponse(
            review_id=review_id,
            content=markdown_text,
        )
    return report
