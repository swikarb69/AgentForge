"""API routes for sandboxed execution and verification."""

from fastapi import APIRouter, HTTPException, Request, status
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
from backend.app.execution.models import (
    CreateExecutionRequest,
    TestSummary,
    VerificationReport,
)
from backend.app.execution.service import ExecutionService

router = APIRouter(prefix="/api/v1/execution", tags=["Execution"])
execution_service = ExecutionService()


class SafeExecutionSummary(BaseModel):
    """Sanitized execution report summary without host workspace or broker paths."""

    execution_id: str
    repository_id: str
    status: str
    execution_success: bool
    patch_applied: bool
    tests_executed: bool
    verification_passed: bool
    duration_seconds: float | None = None
    test_summary: TestSummary | None = None
    failures: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    created_at: str


@router.post(
    "/create",
    response_model=VerificationReport,
    summary="Execute patch in Docker sandbox and return verification report",
    status_code=status.HTTP_200_OK,
)
async def create_execution(
    payload: CreateExecutionRequest,
    request: Request,
) -> VerificationReport:
    """Apply patch to an isolated workspace and verify inside container sandbox."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.WRITE,
        action_label="execute_repository",
    )
    store = get_ownership_store()
    if actor is not None and payload.generation_id:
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
    return await execution_service.execute_and_verify(
        payload,
        owner_actor_id=actor.actor_id if actor is not None else None,
        governance_store=store,
    )


@router.get(
    "/reports",
    response_model=list[VerificationReport],
    summary="List all sandbox verification reports",
    status_code=status.HTTP_200_OK,
)
async def list_execution_reports(request: Request) -> list[VerificationReport]:
    """Retrieve stored verification reports authorized for the actor."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    reports = execution_service.list_reports(governance_store=store)
    if actor is None:
        return reports
    return [
        rep
        for rep in reports
        if can_read_route_repo(
            actor,
            execution_service.get_execution_repository(
                rep.execution_id, governance_store=store
            ),
        )
    ]


@router.get(
    "/summaries",
    response_model=list[SafeExecutionSummary],
    summary="List sanitized execution summaries authorized for the actor",
    status_code=status.HTTP_200_OK,
)
async def list_execution_summaries(request: Request) -> list[SafeExecutionSummary]:
    """Return actor-authorized execution summaries omitting host infrastructure."""
    actor = await resolve_optional_route_actor(request, require_actor=True)
    store = get_ownership_store()
    summaries: list[SafeExecutionSummary] = []
    for rep in execution_service.list_reports(governance_store=store):
        repo_ref = execution_service.get_execution_repository(
            rep.execution_id, governance_store=store
        )
        if not can_read_route_repo(actor, repo_ref):
            continue
        exec_res = rep.execution_result
        summaries.append(
            SafeExecutionSummary(
                execution_id=rep.execution_id,
                repository_id=repo_ref or "unknown",
                status=exec_res.status.value if exec_res else "unknown",
                execution_success=rep.execution_success,
                patch_applied=rep.patch_applied,
                tests_executed=rep.tests_executed,
                verification_passed=rep.verification_passed,
                duration_seconds=exec_res.duration_seconds if exec_res else None,
                test_summary=exec_res.test_summary if exec_res else None,
                failures=list(rep.failures),
                warnings=list(rep.warnings),
                created_at=rep.created_at,
            )
        )
    summaries.sort(key=lambda item: item.created_at, reverse=True)
    return summaries


@router.get(
    "/reports/{execution_id}",
    response_model=VerificationReport,
    summary="Get verification report by execution ID",
    status_code=status.HTTP_200_OK,
)
async def get_execution_report(
    execution_id: str,
    request: Request,
) -> VerificationReport:
    """Retrieve full verification report for an execution run."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    report = execution_service.get_report(execution_id, governance_store=store)
    repo_ref = execution_service.get_execution_repository(
        execution_id, governance_store=store
    )
    enforce_hidden_resource_read(
        actor,
        repo_ref if (report is not None or repo_ref is not None) else None,
        not_found_detail=f"Verification report '{execution_id}' not found.",
    )
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Verification report '{execution_id}' not found.",
        )
    return report
