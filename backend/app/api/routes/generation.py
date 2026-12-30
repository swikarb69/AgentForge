"""API routes for code generation and reviewable patch retrieval."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status

from backend.app.api.dependencies import (
    enforce_hidden_resource_read,
    enforce_route_repo_permission,
    get_ownership_store,
    resolve_optional_route_actor,
)
from backend.app.approval.identity import RepositoryPermission
from backend.app.core.telemetry import record_generation_outcome
from backend.app.generation.models import (
    CreateGenerationRequest,
    GenerationResult,
)
from backend.app.generation.service import GenerationService

router = APIRouter(prefix="/api/v1/generation", tags=["Generation"])
generation_service = GenerationService()


@router.post(
    "/create",
    response_model=GenerationResult,
    summary="Generate proposed code changes and patch artifact for a plan or issue",
    status_code=status.HTTP_200_OK,
)
async def create_generation(
    payload: CreateGenerationRequest,
    request: Request,
) -> GenerationResult:
    """Generate structured code changes and reviewable patch for an authorized plan."""
    actor = await resolve_optional_route_actor(request)
    enforce_route_repo_permission(
        actor,
        payload.repository_path,
        RepositoryPermission.WRITE,
        action_label="create_generation",
    )
    try:
        result = await generation_service.generate_code(
            payload,
            owner_actor_id=actor.actor_id if actor is not None else None,
            governance_store=get_ownership_store(),
        )
        record_generation_outcome(
            success=bool(result.validation and result.validation.valid)
        )
        return result
    except Exception:
        record_generation_outcome(success=False)
        raise


@router.get(
    "/{generation_id}",
    response_model=GenerationResult,
    summary="Get generation result details by ID",
    status_code=status.HTTP_200_OK,
)
async def get_generation(
    generation_id: str,
    request: Request,
) -> GenerationResult:
    """Retrieve full generation result, validation status, and changes."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    result = generation_service.get_generation(generation_id, governance_store=store)
    repo_ref = generation_service.get_generation_repository(
        generation_id, governance_store=store
    )
    enforce_hidden_resource_read(
        actor,
        repo_ref if (result is not None or repo_ref is not None) else None,
        not_found_detail=f"Generation result '{generation_id}' not found.",
    )
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Generation result '{generation_id}' not found.",
        )
    return result


@router.get(
    "/{generation_id}/patch",
    summary="Get unified diff patch artifact as plain text",
    status_code=status.HTTP_200_OK,
)
async def get_generation_patch(
    generation_id: str,
    request: Request,
) -> Response:
    """Retrieve raw unified diff patch text for the specified generation ID."""
    actor = await resolve_optional_route_actor(request)
    store = get_ownership_store()
    result = generation_service.get_generation(generation_id, governance_store=store)
    repo_ref = generation_service.get_generation_repository(
        generation_id, governance_store=store
    )
    enforce_hidden_resource_read(
        actor,
        repo_ref if (result is not None or repo_ref is not None) else None,
        not_found_detail=f"Generation result '{generation_id}' not found.",
    )
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Generation result '{generation_id}' not found.",
        )
    return Response(
        content=result.patch_content,
        media_type="text/plain; charset=utf-8",
    )
