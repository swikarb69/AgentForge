"""Unified service orchestrating Human Approval & Controlled Release."""

from pathlib import Path
from typing import Any

from backend.app.approval.artifact_vault import (
    SqliteArtifactVault,
    StoredArtifact,
)
from backend.app.approval.audit import (
    AuditEventRecord,
    AuditTrailStore,
)
from backend.app.approval.authorization import AuthorizationEngine
from backend.app.approval.decision_service import ApprovalDecisionService
from backend.app.approval.expiration import ExpirationManager
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import (
    IdentityProvider,
    LocalTestIdentityProvider,
    ProductionIdentityProvider,
    UserIdentity,
)
from backend.app.approval.identity_store import SqliteIdentityStore
from backend.app.approval.models import (
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalRiskLevel,
    ApprovalStatus,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.readiness import (
    ReleaseReadinessEngine,
    ReleaseReadinessReport,
)
from backend.app.approval.release_models import (
    ReleaseExecutionRecord,
    ReleaseStatus,
)
from backend.app.approval.release_provider import (
    GitHubReleaseProvider,
    MockReleaseProvider,
    ReleaseProvider,
)
from backend.app.approval.release_service import ControlledReleaseService
from backend.app.approval.request_service import ApprovalRequestService
from backend.app.approval.state_machine import ApprovalStateMachine
from backend.app.core.config import settings


class ApprovalService:
    """Unified facade for requests, decisions, readiness, and release."""

    def __init__(
        self,
        identity_provider: IdentityProvider | None = None,
        auth_engine: AuthorizationEngine | None = None,
        audit_store: AuditTrailStore | None = None,
        state_machine: ApprovalStateMachine | None = None,
        expiration_manager: ExpirationManager | None = None,
        request_service: ApprovalRequestService | None = None,
        decision_service: ApprovalDecisionService | None = None,
        readiness_engine: ReleaseReadinessEngine | None = None,
        release_provider: ReleaseProvider | None = None,
        release_service: ControlledReleaseService | None = None,
        artifact_vault: SqliteArtifactVault | None = None,
        governance_store: SqliteGovernanceStore | None = None,
        identity_store: SqliteIdentityStore | None = None,
    ) -> None:
        self._explicit_identity_provider = identity_provider
        self._default_test_provider: LocalTestIdentityProvider | None = (
            None
            if (settings.is_production or settings.OIDC_ENABLED)
            else LocalTestIdentityProvider(populate_defaults=True)
        )
        self.artifact_vault = artifact_vault or SqliteArtifactVault()
        self.identity_store = identity_store or SqliteIdentityStore(
            vault=self.artifact_vault
        )
        self._default_prod_provider: ProductionIdentityProvider | None = None
        self.governance_store = governance_store or (
            request_service.governance_store
            if request_service and request_service.governance_store is not None
            else SqliteGovernanceStore(vault=self.artifact_vault)
        )
        self.auth_engine = auth_engine or AuthorizationEngine(
            identity_provider=self.identity_provider,
            identity_store=self.identity_store,
        )
        self.audit_store = audit_store or AuditTrailStore(
            governance_store=self.governance_store
        )
        self.state_machine = state_machine or ApprovalStateMachine()
        self.expiration_manager = expiration_manager or ExpirationManager(
            state_machine=self.state_machine,
            audit_store=self.audit_store,
        )
        self.request_service = request_service or ApprovalRequestService(
            auth_engine=self.auth_engine,
            audit_store=self.audit_store,
            state_machine=self.state_machine,
            expiration_manager=self.expiration_manager,
            governance_store=self.governance_store,
        )
        self.decision_service = decision_service or ApprovalDecisionService(
            request_service=self.request_service,
            auth_engine=self.auth_engine,
            state_machine=self.state_machine,
            audit_store=self.audit_store,
        )
        self.readiness_engine = readiness_engine or ReleaseReadinessEngine(
            artifact_vault=self.artifact_vault
        )
        if release_provider is not None:
            self.release_provider: ReleaseProvider = release_provider
        elif release_service is not None:
            self.release_provider = release_service.release_provider
        elif (
            settings.GITHUB_TOKEN and settings.GITHUB_TOKEN.get_secret_value().strip()
        ) or settings.is_production:
            self.release_provider = GitHubReleaseProvider()
        else:
            self.release_provider = MockReleaseProvider()
        self.release_service = release_service or ControlledReleaseService(
            request_service=self.request_service,
            auth_engine=self.auth_engine,
            readiness_engine=self.readiness_engine,
            release_provider=self.release_provider,
            audit_store=self.audit_store,
            artifact_vault=self.artifact_vault,
            governance_store=self.governance_store,
        )

    @property
    def identity_provider(self) -> IdentityProvider:
        """Resolve active identity provider, failing closed in production."""
        if self._explicit_identity_provider is not None:
            return self._explicit_identity_provider
        if settings.is_production or settings.OIDC_ENABLED:
            if self._default_prod_provider is None:
                self._default_prod_provider = ProductionIdentityProvider(
                    identity_store=self.identity_store
                )
            return self._default_prod_provider
        if self._default_test_provider is None:
            self._default_test_provider = LocalTestIdentityProvider(
                populate_defaults=True
            )
        return self._default_test_provider

    @identity_provider.setter
    def identity_provider(self, provider: IdentityProvider | None) -> None:
        self._explicit_identity_provider = provider

    async def authenticate_actor(self, token_or_id: str) -> UserIdentity:
        """Authenticate actor credentials against the configured identity provider."""
        return await self.identity_provider.authenticate(token_or_id)

    def create_approval_request(
        self,
        actor: UserIdentity,
        repository_id: str,
        release_candidate_id: str,
        artifact_binding: ArtifactBinding,
        policy: ApprovalPolicy | None = None,
        risk_level: ApprovalRiskLevel | None = None,
        issue_id: str | None = None,
        plan_id: str | None = None,
        generation_id: str | None = None,
        execution_id: str | None = None,
        review_id: str | None = None,
        repair_id: str | None = None,
        blocking_reasons: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ApprovalRequest:
        """Create and register a new human approval request for a release candidate."""
        self.auth_engine.enforce_can_request_approval(actor, repository_id)

        if artifact_binding.artifact_id is not None:
            self.artifact_vault.get_artifact(
                repository_id=repository_id,
                artifact_id=artifact_binding.artifact_id,
                expected_patch_hash=artifact_binding.patch_hash,
                actor=actor,
            )

        return self.request_service.create_request(
            actor=actor,
            repository_id=repository_id,
            release_candidate_id=release_candidate_id,
            artifact_binding=artifact_binding,
            policy=policy,
            risk_level=risk_level,
            issue_id=issue_id,
            plan_id=plan_id,
            generation_id=generation_id,
            execution_id=execution_id,
            review_id=review_id,
            repair_id=repair_id,
            blocking_reasons=blocking_reasons,
            metadata=metadata,
        )

    def get_approval_request(
        self,
        approval_id: str,
        actor: UserIdentity | None = None,
    ) -> ApprovalRequest:
        """Fetch approval request with expiration check and optional ACL check."""
        request = self.request_service.get_request(approval_id)
        if actor is not None:
            self.auth_engine.enforce_can_read_repository(actor, request.repository_id)
        return request

    def get_request_artifact(
        self,
        approval_id: str,
        actor: UserIdentity,
    ) -> StoredArtifact:
        """Retrieve vault artifact bound to an approval request after READ ACL."""
        request = self.get_approval_request(approval_id, actor=actor)
        binding = request.artifact_binding
        return self.artifact_vault.get_artifact(
            repository_id=request.repository_id,
            artifact_id=binding.artifact_id,
            candidate_id=(
                request.release_candidate_id if binding.artifact_id is None else None
            ),
            artifact_version=(
                binding.artifact_version if binding.artifact_id is None else None
            ),
            expected_patch_hash=binding.patch_hash,
            actor=actor,
        )

    def list_approval_requests(
        self,
        repository_id: str | None = None,
        candidate_id: str | None = None,
        status_filter: str | None = None,
        actor: UserIdentity | None = None,
    ) -> list[ApprovalRequest]:
        """List approval requests filtered by repository, candidate, or status."""
        if actor is not None and repository_id is not None:
            self.auth_engine.enforce_can_read_repository(actor, repository_id)

        st = ApprovalStatus(status_filter) if status_filter else None
        results = self.request_service.list_requests(
            repository_id=repository_id,
            status=st,
        )
        if candidate_id:
            results = [r for r in results if r.release_candidate_id == candidate_id]
        if actor is not None:
            results = [
                r
                for r in results
                if self.auth_engine.check_can_read_repository(
                    actor, r.repository_id
                ).allowed
            ]
        return results

    def submit_decision(
        self,
        actor: UserIdentity,
        approval_id: str,
        outcome: DecisionOutcome,
        comments: str | None = None,
        current_patch_hash: str | None = None,
        current_review_hash: str | None = None,
        associated_artifact_id: str | None = None,
        associated_artifact_version: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ApprovalRequest:
        """Submit an authorized human approval or rejection decision."""
        return self.decision_service.submit_decision(
            actor=actor,
            approval_id=approval_id,
            outcome=outcome,
            reason=comments,
            associated_patch_hash=current_patch_hash,
            associated_review_hash=current_review_hash,
            associated_artifact_id=associated_artifact_id,
            associated_artifact_version=associated_artifact_version,
            metadata=metadata,
        )

    def revoke_approval(
        self,
        actor: UserIdentity,
        approval_id: str,
        reason: str,
    ) -> ApprovalRequest:
        """Revoke a previously granted approval due to new findings or risks."""
        return self.decision_service.revoke_approval(
            actor=actor,
            approval_id=approval_id,
            reason=reason,
        )

    def evaluate_readiness(
        self,
        approval_id: str,
        repository_path: str | Path | None = None,
        plan: Any = None,
        generation_result: Any = None,
        verification_report: Any = None,
        review_report: Any = None,
        repair_session: Any = None,
        current_patch_hash: str | None = None,
        current_review_hash: str | None = None,
        patch_content: str | None = None,
        repair_result: Any = None,
        actor: UserIdentity | None = None,
    ) -> ReleaseReadinessReport:
        """Evaluate complete release readiness criteria across all 13 checks."""
        request = self.get_approval_request(approval_id, actor=actor)
        return self.readiness_engine.evaluate(
            request=request,
            repository_path=repository_path,
            plan=plan,
            generation_result=generation_result,
            verification_report=verification_report,
            review_report=review_report,
            repair_session=repair_session,
            current_patch_hash=current_patch_hash,
            current_review_hash=current_review_hash,
            patch_content=patch_content,
            repair_result=repair_result,
            artifact_vault=self.artifact_vault,
            actor=actor,
        )

    async def execute_release(
        self,
        actor: UserIdentity,
        approval_id: str,
        dry_run: bool = False,
        patch_content: str | None = None,
        commit_message: str | None = None,
        custom_branch_name: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        repository_path: str | Path | None = None,
        plan: Any = None,
        generation_result: Any = None,
        verification_report: Any = None,
        review_report: Any = None,
        repair_session: Any = None,
        repair_result: Any = None,
    ) -> ReleaseExecutionRecord:
        """Authorize and execute release operation creating candidate branch and PR."""
        return await self.release_service.execute_release(
            actor=actor,
            approval_id=approval_id,
            dry_run=dry_run,
            patch_content=patch_content,
            commit_message=commit_message,
            custom_branch_name=custom_branch_name,
            metadata=metadata,
            idempotency_key=idempotency_key,
            repository_path=repository_path,
            plan=plan,
            generation_result=generation_result,
            verification_report=verification_report,
            review_report=review_report,
            repair_session=repair_session,
            repair_result=repair_result,
        )

    def get_release(
        self,
        release_id: str,
        actor: UserIdentity | None = None,
    ) -> ReleaseExecutionRecord | None:
        """Fetch release execution record by ID with optional repository ACL check."""
        record = self.release_service.get_release(release_id)
        if record is not None and actor is not None:
            self.auth_engine.enforce_can_read_repository(actor, record.repository_id)
        return record

    def list_releases(
        self,
        repository_id: str | None = None,
        status: ReleaseStatus | None = None,
        actor: UserIdentity | None = None,
    ) -> list[ReleaseExecutionRecord]:
        """List recorded releases matching filter criteria with optional ACL filter."""
        if actor is not None and repository_id is not None:
            self.auth_engine.enforce_can_read_repository(actor, repository_id)
        records = self.release_service.list_releases(
            repository_id=repository_id,
            status=status,
        )
        if actor is not None:
            records = [
                rec
                for rec in records
                if self.auth_engine.check_can_read_repository(
                    actor, rec.repository_id
                ).allowed
            ]
        return records

    def get_audit_trail(
        self,
        approval_id: str,
        actor: UserIdentity | None = None,
    ) -> list[AuditEventRecord]:
        """Retrieve complete chronological audit events for an approval request."""
        if actor is not None:
            self.get_approval_request(approval_id, actor=actor)
        return self.audit_store.get_events(approval_id)

    def verify_audit_integrity(
        self,
        approval_id: str,
        actor: UserIdentity | None = None,
    ) -> tuple[bool, list[str]]:
        """Verify SHA-256 hash-chain integrity of audit log for an approval request."""
        if actor is not None:
            self.get_approval_request(approval_id, actor=actor)
        return self.audit_store.verify_integrity(approval_id)
