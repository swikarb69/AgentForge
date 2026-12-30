"""API routes for automated debugging and repair engine."""

from fastapi import APIRouter, HTTPException, Request, status

from backend.app.api.dependencies import (
    can_read_route_repo,
    enforce_hidden_resource_read,
    enforce_linked_resource_access,
    enforce_route_repo_permission,
    get_ownership_store,
    resolve_optional_route_actor,
)
from backend.app.approval.identity import RepositoryPermission
from backend.app.debugging.models import (
    RepairAttempt,
    RepairRequest,
    RepairResult,
)
from backend.app.debugging.service import DebuggingService

router = APIRouter(prefix="/api/v1/debugging", tags=["Debugging"])
debugging_service = DebuggingService()


@router.post(
    "/repair",
    response_model=RepairResult,
    summary="Initiate bounded automated repair session for a failed execution",
    status_code=status.HTTP_200_OK,
)
async def create_repair_session(
    payload: RepairRequest,
    request: Request,
) -> RepairResult:
    """Classify failures, diagnose root causes, generate bounded repairs, and verify."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.WRITE,
        action_label="execute_repository",
    )
    store = get_ownership_store()
    if actor is not None:
        exec_repo = (
            debugging_service.execution_service.get_execution_repository(
                payload.execution_id, governance_store=store
            )
            if debugging_service.execution_service is not None
            else None
        )
        enforce_linked_resource_access(
            actor,
            resource_type="execution",
            resource_id=payload.execution_id,
            in_memory_repos=exec_repo,
        )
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
    try:
        return await debugging_service.start_repair(
            payload,
            owner_actor_id=actor.actor_id if actor is not None else None,
            governance_store=store,
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Automated repair execution failed: {err!s}",
        ) from err


@router.get(
    "/repairs",
    response_model=list[RepairResult],
    summary="List all automated repair sessions",
    status_code=status.HTTP_200_OK,
)
async def list_repairs(request: Request) -> list[RepairResult]:
    """Retrieve stored repair session results authorized for the actor."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    repairs = debugging_service.list_repairs(governance_store=store)
    if actor is None:
        return repairs
    return [r for r in repairs if can_read_route_repo(actor, r.repository_path)]


@router.get(
    "/repair/{repair_id}",
    response_model=RepairResult,
    summary="Get automated repair session details by ID",
    status_code=status.HTTP_200_OK,
)
async def get_repair(repair_id: str, request: Request) -> RepairResult:
    """Retrieve complete repair session result, verdict, and current state."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    repair = debugging_service.get_repair(repair_id, governance_store=store)
    repo_ref = debugging_service.get_repair_repository(
        repair_id, governance_store=store
    )
    enforce_hidden_resource_read(
        actor,
        repo_ref if (repair is not None or repo_ref is not None) else None,
        not_found_detail=f"Repair session '{repair_id}' not found.",
    )
    if repair is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repair session '{repair_id}' not found.",
        )
    return repair


@router.get(
    "/repair/{repair_id}/history",
    response_model=list[RepairAttempt],
    summary="Get attempt history and state transitions for a repair session",
    status_code=status.HTTP_200_OK,
)
async def get_repair_history(
    repair_id: str,
    request: Request,
) -> list[RepairAttempt]:
    """Retrieve chronological attempts and state transitions for a repair session."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    repair = debugging_service.get_repair(repair_id, governance_store=store)
    repo_ref = debugging_service.get_repair_repository(
        repair_id, governance_store=store
    )
    enforce_hidden_resource_read(
        actor,
        repo_ref if (repair is not None or repo_ref is not None) else None,
        not_found_detail=f"Repair session '{repair_id}' not found.",
    )
    history = debugging_service.get_repair_history(repair_id, governance_store=store)
    if history is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repair session '{repair_id}' not found.",
        )
    return history
