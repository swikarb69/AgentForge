"""FastAPI REST routes for Human Approval & Controlled Release engine."""

from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from backend.app.approval.audit import AuditEventRecord
from backend.app.approval.exceptions import (
    ApprovalError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalPolicyViolationError,
    ApprovalRevokedError,
    ApprovalValidationError,
    ArtifactMismatchError,
    ArtifactVaultError,
    ConflictingDecisionError,
    IdentityVerificationError,
    InvalidStateTransitionError,
    ReleaseAuthorizationError,
    ReleaseConflictError,
    ReleaseError,
    ReleaseNotReadyError,
    ReleaseProviderError,
    RepositoryPermissionError,
    SeparationOfDutiesError,
    UnauthorizedApproverError,
)
from backend.app.approval.identity import UserIdentity
from backend.app.approval.models import (
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalRiskLevel,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.readiness import ReleaseReadinessReport
from backend.app.approval.release_models import (
    ReleaseExecutionRecord,
    ReleaseStatus,
)
from backend.app.approval.service import ApprovalService
from backend.app.review.models import redact_secrets

router = APIRouter(prefix="/api/v1/approval", tags=["Approval & Release"])
approval_service = ApprovalService()


# ============================================================================
# Request / Response Schemas
# ============================================================================


class CreateApprovalRequestPayload(BaseModel):
    """Payload to initiate a human approval request."""

    repository_id: str = Field(description="Target repository identifier or path")
    release_candidate_id: str = Field(description="Unique candidate identifier")
    artifact_binding: ArtifactBinding = Field(
        description="Bound artifact cryptographic hashes"
    )
    actor_token: str | None = Field(
        default=None,
        description="Authentication token or actor ID (optional for BFF/header auth)",
    )
    policy: ApprovalPolicy | None = Field(
        default=None, description="Optional custom approval policy"
    )
    risk_level: ApprovalRiskLevel | None = Field(
        default=None, description="Optional assessed risk level"
    )
    issue_id: str | None = Field(default=None, description="Linked issue ID")
    plan_id: str | None = Field(default=None, description="Linked plan ID")
    generation_id: str | None = Field(default=None, description="Linked generation ID")
    execution_id: str | None = Field(default=None, description="Linked execution ID")
    review_id: str | None = Field(default=None, description="Linked review ID")
    repair_id: str | None = Field(default=None, description="Linked repair ID")
    blocking_reasons: list[str] = Field(
        default_factory=list, description="Initial known blocker descriptions"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Supplementary request metadata"
    )


class DecisionPayload(BaseModel):
    """Payload to submit a human approval decision."""

    actor_token: str | None = Field(
        default=None,
        description="Authentication token or actor ID (optional for BFF/header auth)",
    )
    outcome: DecisionOutcome = Field(description="Decision outcome")
    comments: str | None = Field(
        default=None, description="Optional reviewer remarks or rationale"
    )
    current_patch_hash: str | None = Field(
        default=None, description="Observed patch hash for validation"
    )
    current_review_hash: str | None = Field(
        default=None, description="Observed review hash for validation"
    )
    associated_artifact_id: str | None = Field(
        default=None, description="Server-side vault artifact ID reviewed"
    )
    associated_artifact_version: int | None = Field(
        default=None, ge=1, description="Artifact version reviewed"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Supplementary decision metadata"
    )


class RevocationPayload(BaseModel):
    """Payload to revoke a previously granted approval."""

    actor_token: str | None = Field(
        default=None,
        description="Authentication token or actor ID (optional for BFF/header auth)",
    )
    reason: str = Field(description="Detailed explanation for revocation")
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Supplementary metadata"
    )


class ReleasePayload(BaseModel):
    """Payload to trigger a controlled release operation."""

    actor_token: str | None = Field(
        default=None,
        description="Authentication token or actor ID (optional for BFF/header auth)",
    )
    dry_run: bool = Field(
        default=False, description="Simulate release without upstream PR creation"
    )
    patch_content: str | None = Field(
        default=None,
        description=(
            "Exact approved patch contents to verify against bound SHA-256 hash"
        ),
    )
    commit_message: str | None = Field(default=None, description="Git commit message")
    custom_branch_name: str | None = Field(
        default=None, description="Explicit release candidate branch name"
    )
    idempotency_key: str | None = Field(
        default=None, description="Optional release idempotency key"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Supplementary release metadata"
    )


class AuditIntegrityResponse(BaseModel):
    """Response verifying cryptographic hash-chain integrity of audit log."""

    approval_id: str = Field(description="Approval request identifier")
    is_valid: bool = Field(description="True if cryptographic hash chain is intact")
    violations: list[str] = Field(
        default_factory=list, description="Integrity violation descriptions"
    )
    total_events: int = Field(description="Total recorded events in chain")


class ApprovalArtifactResponse(BaseModel):
    """Sanitized vault patch artifact details exposed to authorized readers."""

    approval_id: str = Field(description="Approval request identifier")
    repository_id: str = Field(description="Authorized repository identifier")
    release_candidate_id: str = Field(description="Release candidate identifier")
    artifact_id: str = Field(description="Immutable server vault artifact identifier")
    artifact_version: int = Field(description="Artifact version in vault")
    artifact_type: str = Field(description="Artifact classification")
    patch_sha256: str = Field(
        description="Verified SHA-256 hex digest of patch_content"
    )
    evidence_digest: str = Field(description="Verified digest of bound evidence")
    plan_id: str | None = Field(default=None)
    generation_id: str | None = Field(default=None)
    repair_id: str | None = Field(default=None)
    authorized_files: list[str] = Field(default_factory=list)
    patch_content: str = Field(description="Exact UTF-8 unified diff patch bytes")
    created_at: str = Field(description="Artifact creation timestamp")


# ============================================================================
# Error Mapping Helper
# ============================================================================


def handle_approval_exception(err: Exception) -> None:
    """Map domain exceptions to corresponding FastAPI HTTP status codes."""
    safe_detail = redact_secrets(str(err))
    if isinstance(err, ApprovalNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=safe_detail)
    if isinstance(err, ReleaseConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=safe_detail)
    if isinstance(err, IdentityVerificationError):
        # Return HTTP 401 without leaking internal token/JWKS validation specifics
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required or invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if isinstance(
        err,
        (
            SeparationOfDutiesError,
            UnauthorizedApproverError,
            RepositoryPermissionError,
            ReleaseAuthorizationError,
        ),
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=safe_detail)
    if isinstance(
        err,
        (
            ApprovalExpiredError,
            ApprovalRevokedError,
            InvalidStateTransitionError,
            ArtifactMismatchError,
            ArtifactVaultError,
            ConflictingDecisionError,
            ReleaseNotReadyError,
            ApprovalPolicyViolationError,
            ApprovalValidationError,
        ),
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=safe_detail)
    if isinstance(err, ReleaseProviderError):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=safe_detail)
    if isinstance(err, (ApprovalError, ReleaseError)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=safe_detail)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=safe_detail
    )


# ============================================================================
# API Endpoints
# ============================================================================


async def _authenticate_write_actor(
    request: Request,
    *,
    body_token: str | None = None,
    authorization: str | None = None,
    x_actor_token: str | None = None,
    x_csrf_token: str | None = None,
) -> UserIdentity:
    """Authenticate actor on POST routes via header/BFF session or test body token."""
    from backend.app.api.routes.auth import resolve_authenticated_actor
    from backend.app.core.config import settings

    has_header_or_session = (
        authorization is not None
        or x_actor_token is not None
        or getattr(request.state, "oidc_actor", None) is not None
        or bool(request.cookies.get(settings.BFF_COOKIE_NAME))
    )
    if has_header_or_session:
        actor = await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        # Check for conflicting body credential if supplied
        cleaned_body = (body_token or "").strip()
        if cleaned_body and cleaned_body not in ("header", "bff_session"):
            bearer_raw = (
                authorization.strip().split(None, 1)[1].strip()
                if authorization and " " in authorization.strip()
                else None
            )
            header_tok = bearer_raw or (
                x_actor_token.strip() if x_actor_token else None
            )
            if header_tok is None or header_tok != cleaned_body:
                raise IdentityVerificationError(
                    "Conflicting actor authentication credentials supplied."
                )
        return actor

    if settings.is_production or settings.OIDC_ENABLED:
        # In OIDC/production, caller must present real Bearer JWT or BFF session
        if not body_token or not body_token.strip():
            raise IdentityVerificationError("Authentication credentials are required.")
        return await approval_service.authenticate_actor(body_token)

    if not body_token or not body_token.strip():
        raise IdentityVerificationError("Authentication credentials are required.")
    return await approval_service.authenticate_actor(body_token)


@router.post(
    "/requests",
    response_model=ApprovalRequest,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new human approval request",
)
async def create_approval_request(
    payload: CreateApprovalRequestPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> ApprovalRequest:
    """Register a new release candidate for human authorization and review."""
    try:
        actor = await _authenticate_write_actor(
            request,
            body_token=payload.actor_token,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        return approval_service.create_approval_request(
            actor=actor,
            repository_id=payload.repository_id,
            release_candidate_id=payload.release_candidate_id,
            artifact_binding=payload.artifact_binding,
            policy=payload.policy,
            risk_level=payload.risk_level,
            issue_id=payload.issue_id,
            plan_id=payload.plan_id,
            generation_id=payload.generation_id,
            execution_id=payload.execution_id,
            review_id=payload.review_id,
            repair_id=payload.repair_id,
            blocking_reasons=payload.blocking_reasons,
            metadata=payload.metadata,
        )
    except Exception as err:
        handle_approval_exception(err)
        raise  # unreachable, satisfies type checker


async def _authenticate_read_actor(
    request: Request | None = None,
    authorization: str | None = None,
    x_actor_token: str | None = None,
) -> UserIdentity:
    """Authenticate an actor for read requests strictly via headers or BFF cookie.

    Only ``Authorization: Bearer <token>``, ``X-Actor-Token``, or server-side
    BFF session cookies are accepted so actor credentials never appear in URL
    query strings or logs. Shared API keys do NOT establish actor identity.
    """
    if request is not None:
        from backend.app.api.routes.auth import resolve_authenticated_actor

        return await resolve_authenticated_actor(
            request,
            authorization=authorization,
            x_actor_token=x_actor_token,
            require_csrf_on_cookie_write=False,
        )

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

    if not candidates:
        raise IdentityVerificationError(
            "Actor authentication credentials are required to read approval data."
        )

    if len(set(candidates)) > 1:
        raise IdentityVerificationError(
            "Conflicting actor authentication credentials supplied."
        )

    return await approval_service.authenticate_actor(candidates[0])


@router.get(
    "/requests",
    response_model=list[ApprovalRequest],
    summary="List approval requests matching criteria",
)
async def list_approval_requests(
    request: Request,
    repository_id: Annotated[str | None, Query()] = None,
    candidate_id: Annotated[str | None, Query()] = None,
    request_status: Annotated[str | None, Query(alias="status")] = None,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> list[ApprovalRequest]:
    """List approval requests authorized for the authenticated actor."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        return approval_service.list_approval_requests(
            repository_id=repository_id,
            candidate_id=candidate_id,
            status_filter=request_status,
            actor=actor,
        )
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/requests/{approval_id}",
    response_model=ApprovalRequest,
    summary="Get approval request details and on-read expiration status",
)
async def get_approval_request(
    approval_id: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> ApprovalRequest:
    """Retrieve approval request by ID after enforcing repository authorization."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        try:
            return approval_service.get_approval_request(approval_id, actor=actor)
        except (ApprovalNotFoundError, RepositoryPermissionError):
            raise RepositoryPermissionError(
                "Access denied or resource not found."
            ) from None
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/requests/{approval_id}/artifact",
    response_model=ApprovalArtifactResponse,
    summary="Inspect bound immutable patch artifact for an approval request",
)
async def get_approval_request_artifact(
    approval_id: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> ApprovalArtifactResponse:
    """Return verified bound patch content after enforcing repository READ ACL."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        try:
            stored = approval_service.get_request_artifact(approval_id, actor=actor)
        except (ApprovalNotFoundError, RepositoryPermissionError):
            raise RepositoryPermissionError(
                "Access denied or resource not found."
            ) from None
        except ArtifactVaultError as err:
            if "not found" in str(err).lower():
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Bound patch artifact is not stored in the vault.",
                ) from None
            raise
        return ApprovalArtifactResponse(
            approval_id=approval_id,
            repository_id=stored.repository_id,
            release_candidate_id=stored.candidate_id,
            artifact_id=stored.artifact_id,
            artifact_version=stored.artifact_version,
            artifact_type=stored.artifact_type.value,
            patch_sha256=stored.patch_sha256,
            evidence_digest=stored.evidence_digest,
            plan_id=stored.plan_id,
            generation_id=stored.generation_id,
            repair_id=stored.repair_id,
            authorized_files=list(stored.evidence.authorized_files),
            patch_content=stored.patch_content,
            created_at=stored.created_at,
        )
    except HTTPException:
        raise
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.post(
    "/requests/{approval_id}/decide",
    response_model=ApprovalRequest,
    summary="Submit an authorized human approval or rejection decision",
)
async def submit_decision(
    approval_id: str,
    payload: DecisionPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> ApprovalRequest:
    """Record an immutable, cryptographically-bound decision by a human reviewer."""
    try:
        actor = await _authenticate_write_actor(
            request,
            body_token=payload.actor_token,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        return approval_service.submit_decision(
            actor=actor,
            approval_id=approval_id,
            outcome=payload.outcome,
            comments=payload.comments,
            current_patch_hash=payload.current_patch_hash,
            current_review_hash=payload.current_review_hash,
            associated_artifact_id=payload.associated_artifact_id,
            associated_artifact_version=payload.associated_artifact_version,
            metadata=payload.metadata,
        )
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.post(
    "/requests/{approval_id}/revoke",
    response_model=ApprovalRequest,
    summary="Revoke previously granted approval",
)
async def revoke_approval(
    approval_id: str,
    payload: RevocationPayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> ApprovalRequest:
    """Revoke approval status due to new findings, test failures, or risks."""
    try:
        actor = await _authenticate_write_actor(
            request,
            body_token=payload.actor_token,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        return approval_service.revoke_approval(
            actor=actor,
            approval_id=approval_id,
            reason=payload.reason,
        )
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/requests/{approval_id}/readiness",
    response_model=ReleaseReadinessReport,
    summary="Evaluate full release readiness criteria across all 13 checks",
)
async def evaluate_readiness(
    approval_id: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> ReleaseReadinessReport:
    """Inspect release candidate readiness before triggering shipping."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        try:
            return approval_service.evaluate_readiness(approval_id, actor=actor)
        except (ApprovalNotFoundError, RepositoryPermissionError):
            raise RepositoryPermissionError(
                "Access denied or resource not found."
            ) from None
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.post(
    "/requests/{approval_id}/release",
    response_model=ReleaseExecutionRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Execute controlled release operation creating release branch and PR",
)
async def execute_release(
    approval_id: str,
    payload: ReleasePayload,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> ReleaseExecutionRecord:
    """Authorize and execute release operation. Never merges to default branch."""
    try:
        actor = await _authenticate_write_actor(
            request,
            body_token=payload.actor_token,
            authorization=authorization,
            x_actor_token=x_actor_token,
            x_csrf_token=x_csrf_token,
        )
        return await approval_service.execute_release(
            actor=actor,
            approval_id=approval_id,
            dry_run=payload.dry_run,
            patch_content=payload.patch_content,
            commit_message=payload.commit_message,
            custom_branch_name=payload.custom_branch_name,
            idempotency_key=payload.idempotency_key,
            metadata=payload.metadata,
        )
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/requests/{approval_id}/audit",
    response_model=list[AuditEventRecord],
    summary="Retrieve chronological audit log for approval request",
)
async def get_audit_trail(
    approval_id: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> list[AuditEventRecord]:
    """Retrieve tamper-evident audit history for authorized repository actors."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        try:
            return approval_service.get_audit_trail(approval_id, actor=actor)
        except (ApprovalNotFoundError, RepositoryPermissionError):
            raise RepositoryPermissionError(
                "Access denied or resource not found."
            ) from None
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/requests/{approval_id}/audit/verify",
    response_model=AuditIntegrityResponse,
    summary="Verify cryptographic hash-chain integrity of audit log",
)
async def verify_audit_integrity(
    approval_id: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> AuditIntegrityResponse:
    """Verify SHA-256 hash chaining without leaking repository existence."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        try:
            is_valid, violations = approval_service.verify_audit_integrity(
                approval_id, actor=actor
            )
            events = approval_service.get_audit_trail(approval_id, actor=actor)
        except (ApprovalNotFoundError, RepositoryPermissionError):
            raise RepositoryPermissionError(
                "Access denied or resource not found."
            ) from None
        return AuditIntegrityResponse(
            approval_id=approval_id,
            is_valid=is_valid,
            violations=violations,
            total_events=len(events),
        )
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/releases/{release_id}",
    response_model=ReleaseExecutionRecord,
    summary="Retrieve details of a controlled release operation",
)
async def get_release(
    release_id: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> ReleaseExecutionRecord:
    """Look up release execution record by ID after verifying repository ACL."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        try:
            record = approval_service.get_release(release_id, actor=actor)
        except RepositoryPermissionError:
            raise RepositoryPermissionError(
                "Access denied or resource not found."
            ) from None
        if not record:
            raise RepositoryPermissionError("Access denied or resource not found.")
        return record
    except Exception as err:
        handle_approval_exception(err)
        raise


@router.get(
    "/releases",
    response_model=list[ReleaseExecutionRecord],
    summary="List controlled release operations matching filter criteria",
)
async def list_releases(
    request: Request,
    repository_id: Annotated[str | None, Query()] = None,
    release_status: Annotated[ReleaseStatus | None, Query(alias="status")] = None,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_actor_token: Annotated[str | None, Header(alias="X-Actor-Token")] = None,
) -> list[ReleaseExecutionRecord]:
    """List recorded release operations authorized for the authenticated actor."""
    try:
        actor = await _authenticate_read_actor(
            request=request,
            authorization=authorization,
            x_actor_token=x_actor_token,
        )
        return approval_service.list_releases(
            repository_id=repository_id,
            status=release_status,
            actor=actor,
        )
    except Exception as err:
        handle_approval_exception(err)
        raise
