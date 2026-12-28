"""API endpoints for implementation planning and plan validation."""

from fastapi import APIRouter, HTTPException, Request, status

from backend.app.api.dependencies import (
    enforce_route_repo_permission,
    resolve_optional_route_actor,
)
from backend.app.approval.identity import RepositoryPermission
from backend.app.planning.models import (
    CreatePlanRequest,
    ImplementationPlan,
    PlanValidation,
    ValidatePlanRequest,
)
from backend.app.planning.service import PlanningEngine

router = APIRouter(prefix="/api/v1/planning", tags=["Planning"])
planning_engine = PlanningEngine()


@router.post(
    "/create",
    response_model=ImplementationPlan,
    summary="Generate a validated deterministic implementation plan for an issue",
    status_code=status.HTTP_200_OK,
)
async def create_plan(
    payload: CreatePlanRequest,
    request: Request,
) -> ImplementationPlan:
    """Generate an implementation plan from repository and issue context."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.WRITE,
        action_label="create_plan",
    )
    try:
        return planning_engine.create_plan(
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
            detail=f"Failed to generate implementation plan: {err!s}",
        ) from err


@router.post(
    "/validate",
    response_model=PlanValidation,
    summary="Validate an existing implementation plan",
    status_code=status.HTTP_200_OK,
)
async def validate_plan(
    payload: ValidatePlanRequest,
    request: Request,
) -> PlanValidation:
    """Validate structural and dependency rules of an implementation plan."""
    await resolve_optional_route_actor(request)
    try:
        return planning_engine.validate_plan(plan=payload.plan)
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to validate plan: {err!s}",
        ) from err
