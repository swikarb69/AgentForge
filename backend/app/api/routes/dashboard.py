"""Authenticated, actor-scoped Dashboard aggregation endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field

from backend.app.api.dependencies import (
    can_read_route_repo,
    get_ownership_store,
    resolve_optional_route_actor,
)
from backend.app.api.routes import approval as approval_routes
from backend.app.api.routes import execution as execution_routes
from backend.app.api.routes.repositories import (
    AuthorizedRepositoryEntry,
    list_authorized_repositories,
)
from backend.app.approval.models import ApprovalStatus
from backend.app.orchestration.service import (
    OrchestrationService,
    get_orchestration_service,
)
from backend.app.orchestration.states import WorkflowStatus

router = APIRouter(prefix="/api/v1/dashboard", tags=["Dashboard"])


class DashboardActorSummary(BaseModel):
    """Minimal authenticated actor summary safe for browser UI display."""

    actor_id: str
    username: str
    display_name: str
    roles: list[str] = Field(default_factory=list)
    auth_provider: str


class WorkflowCountsSummary(BaseModel):
    """Workflow status counters scoped strictly to actor-readable repositories."""

    total: int = 0
    active: int = 0
    waiting_for_approval: int = 0
    completed: int = 0
    failed: int = 0
    paused: int = 0
    cancelled: int = 0


class DashboardWorkflowItem(BaseModel):
    """Sanitized recent workflow summary."""

    workflow_id: str
    repository_reference: str
    issue_reference: str
    status: str
    current_stage: str | None = None
    requested_by: str
    created_at: str
    updated_at: str


class ApprovalCountsSummary(BaseModel):
    """Approval queue counters scoped strictly to actor-readable repositories."""

    total: int = 0
    pending: int = 0
    approved: int = 0
    rejected: int = 0
    changes_requested: int = 0
    revoked: int = 0
    expired: int = 0
    blocked: int = 0


class DashboardApprovalItem(BaseModel):
    """Sanitized approval summary card."""

    approval_id: str
    repository_id: str
    release_candidate_id: str
    status: str
    risk_level: str
    requested_by: str
    created_at: str
    expires_at: str | None = None


class DashboardExecutionItem(BaseModel):
    """Sanitized execution verification summary (zero host/broker exposure)."""

    execution_id: str
    repository_id: str
    execution_success: bool
    patch_applied: bool
    tests_executed: bool
    verification_passed: bool
    failures_count: int = 0
    created_at: str


class DashboardActivityItem(BaseModel):
    """Chronological recent event derived from actor-authorized records."""

    id: str
    kind: str
    repository_id: str
    title: str
    status: str
    actor_id: str | None = None
    timestamp: str


class DashboardSummaryResponse(BaseModel):
    """User-scoped dashboard payload without global cross-tenant leakage."""

    actor: DashboardActorSummary
    authorized_repositories_count: int = 0
    repositories: list[AuthorizedRepositoryEntry] = Field(default_factory=list)
    workflow_counts: WorkflowCountsSummary = Field(
        default_factory=WorkflowCountsSummary
    )
    recent_workflows: list[DashboardWorkflowItem] = Field(default_factory=list)
    approval_counts: ApprovalCountsSummary = Field(
        default_factory=ApprovalCountsSummary
    )
    pending_approvals: list[DashboardApprovalItem] = Field(default_factory=list)
    recent_executions: list[DashboardExecutionItem] = Field(default_factory=list)
    recent_activity: list[DashboardActivityItem] = Field(default_factory=list)


@router.get(
    "/summary",
    response_model=DashboardSummaryResponse,
    summary="Get User-Scoped Engineering Dashboard Summary",
    status_code=status.HTTP_200_OK,
)
async def get_dashboard_summary(
    request: Request,
    wf_service: Annotated[OrchestrationService, Depends(get_orchestration_service)],
) -> DashboardSummaryResponse:
    """Return actor-authorized repositories, workflows, approvals, and executions."""
    actor = await resolve_optional_route_actor(request, require_actor=True)
    if actor is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required or invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    repo_dir = await list_authorized_repositories(request=request, repository_id=None)

    # Filter workflows strictly by READ ACL
    total_wf = await wf_service.count_workflows()
    all_runs = list(await wf_service.list_workflows(limit=max(200, total_wf), offset=0))
    auth_runs = [
        run for run in all_runs if can_read_route_repo(actor, run.repository_reference)
    ]

    active_states = {
        WorkflowStatus.CREATED,
        WorkflowStatus.QUEUED,
        WorkflowStatus.RUNNING,
        WorkflowStatus.RETRYING,
    }
    wf_counts = WorkflowCountsSummary(
        total=len(auth_runs),
        active=sum(1 for r in auth_runs if r.status in active_states),
        waiting_for_approval=sum(
            1 for r in auth_runs if r.status == WorkflowStatus.WAITING_FOR_APPROVAL
        ),
        completed=sum(1 for r in auth_runs if r.status == WorkflowStatus.COMPLETED),
        failed=sum(
            1
            for r in auth_runs
            if r.status in (WorkflowStatus.FAILED, WorkflowStatus.BLOCKED)
        ),
        paused=sum(1 for r in auth_runs if r.status == WorkflowStatus.PAUSED),
        cancelled=sum(1 for r in auth_runs if r.status == WorkflowStatus.CANCELLED),
    )

    sorted_runs = sorted(auth_runs, key=lambda r: r.last_updated_at, reverse=True)
    recent_workflows = [
        DashboardWorkflowItem(
            workflow_id=r.workflow_id,
            repository_reference=r.repository_reference,
            issue_reference=r.issue_reference,
            status=r.status.value,
            current_stage=r.current_stage.value if r.current_stage else None,
            requested_by=r.requested_by,
            created_at=r.created_at.isoformat(),
            updated_at=r.last_updated_at.isoformat(),
        )
        for r in sorted_runs[:5]
    ]

    # Filter approvals strictly by READ ACL via ApprovalService
    auth_approvals = approval_routes.approval_service.list_approval_requests(
        actor=actor
    )
    appr_counts = ApprovalCountsSummary(
        total=len(auth_approvals),
        pending=sum(1 for a in auth_approvals if a.status == ApprovalStatus.PENDING),
        approved=sum(1 for a in auth_approvals if a.status == ApprovalStatus.APPROVED),
        rejected=sum(1 for a in auth_approvals if a.status == ApprovalStatus.REJECTED),
        changes_requested=sum(
            1 for a in auth_approvals if a.status == ApprovalStatus.CHANGES_REQUESTED
        ),
        revoked=sum(1 for a in auth_approvals if a.status == ApprovalStatus.REVOKED),
        expired=sum(1 for a in auth_approvals if a.status == ApprovalStatus.EXPIRED),
        blocked=sum(1 for a in auth_approvals if a.status == ApprovalStatus.BLOCKED),
    )

    sorted_pending = sorted(
        (a for a in auth_approvals if a.status == ApprovalStatus.PENDING),
        key=lambda a: a.created_at,
        reverse=True,
    )
    pending_approvals = [
        DashboardApprovalItem(
            approval_id=a.approval_id,
            repository_id=a.repository_id,
            release_candidate_id=a.release_candidate_id,
            status=a.status.value,
            risk_level=a.risk_level.value,
            requested_by=a.requested_by,
            created_at=a.created_at,
            expires_at=a.expires_at,
        )
        for a in sorted_pending[:5]
    ]

    # Filter recent executions strictly by READ ACL (omitting host workspace paths)
    store = get_ownership_store()
    raw_execs = execution_routes.execution_service.list_reports(governance_store=store)
    auth_execs: list[tuple[str, Any]] = []
    for rep in raw_execs:
        repo_ref = execution_routes.execution_service.get_execution_repository(
            rep.execution_id, governance_store=store
        )
        if can_read_route_repo(actor, repo_ref):
            assert_repo = repo_ref or "unknown"
            auth_execs.append((assert_repo, rep))

    auth_execs.sort(key=lambda pair: pair[1].created_at, reverse=True)
    recent_executions = [
        DashboardExecutionItem(
            execution_id=rep.execution_id,
            repository_id=repo_ref,
            execution_success=rep.execution_success,
            patch_applied=rep.patch_applied,
            tests_executed=rep.tests_executed,
            verification_passed=rep.verification_passed,
            failures_count=len(rep.failures),
            created_at=rep.created_at,
        )
        for repo_ref, rep in auth_execs[:5]
    ]

    # Merge authorized recent activity chronologically
    activity: list[DashboardActivityItem] = []
    for r in sorted_runs[:5]:
        activity.append(
            DashboardActivityItem(
                id=f"wf:{r.workflow_id}",
                kind="workflow",
                repository_id=r.repository_reference,
                title=f"Workflow {r.workflow_id} ({r.issue_reference})",
                status=r.status.value,
                actor_id=r.requested_by,
                timestamp=r.last_updated_at.isoformat(),
            )
        )
    for a in sorted(auth_approvals, key=lambda x: x.updated_at, reverse=True)[:5]:
        activity.append(
            DashboardActivityItem(
                id=f"appr:{a.approval_id}",
                kind="approval",
                repository_id=a.repository_id,
                title=f"Approval {a.release_candidate_id}",
                status=a.status.value,
                actor_id=a.requested_by,
                timestamp=a.updated_at,
            )
        )
    for repo_ref, rep in auth_execs[:5]:
        activity.append(
            DashboardActivityItem(
                id=f"exec:{rep.execution_id}",
                kind="execution",
                repository_id=repo_ref,
                title=f"Verification {rep.execution_id}",
                status="passed" if rep.verification_passed else "failed",
                actor_id=None,
                timestamp=rep.created_at,
            )
        )
    activity.sort(key=lambda item: item.timestamp, reverse=True)

    return DashboardSummaryResponse(
        actor=DashboardActorSummary(
            actor_id=actor.actor_id,
            username=actor.username,
            display_name=actor.display_name,
            roles=[r.value for r in actor.roles],
            auth_provider=actor.auth_provider,
        ),
        authorized_repositories_count=len(repo_dir.repositories),
        repositories=repo_dir.repositories,
        workflow_counts=wf_counts,
        recent_workflows=recent_workflows,
        approval_counts=appr_counts,
        pending_approvals=pending_approvals,
        recent_executions=recent_executions,
        recent_activity=activity[:10],
    )
