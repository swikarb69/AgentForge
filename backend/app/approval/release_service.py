"""Controlled release service orchestrating authorized shipping and PR creation."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.app.approval.artifact_vault import SqliteArtifactVault, StoredArtifact
from backend.app.approval.audit import AuditTrailStore
from backend.app.approval.authorization import AuthorizationEngine
from backend.app.approval.exceptions import (
    ArtifactMismatchError,
    ArtifactVaultError,
    ReleaseAuthorizationError,
    ReleaseConflictError,
    ReleaseNotReadyError,
    ReleaseProviderError,
)
from backend.app.approval.governance_store import (
    ReleaseReservationStatus,
    SqliteGovernanceStore,
)
from backend.app.approval.identity import UserIdentity
from backend.app.approval.integrity import (
    compute_patch_sha256,
    verify_patch_integrity,
)
from backend.app.approval.models import ApprovalRequest, ApprovalStatus
from backend.app.approval.readiness import (
    ReleaseReadinessEngine,
    ReleaseReadinessReport,
)
from backend.app.approval.release_models import (
    PullRequestMetadata,
    ReleaseExecutionRecord,
    ReleaseStatus,
)
from backend.app.approval.release_provider import (
    GitHubReleaseProvider,
    MockReleaseProvider,
    ReleaseProvider,
)
from backend.app.approval.request_service import ApprovalRequestService
from backend.app.core.config import settings
from backend.app.review.models import redact_secrets


class ControlledReleaseService:
    """Orchestrates authorized, verified release operations and PR creation."""

    def __init__(
        self,
        request_service: ApprovalRequestService,
        auth_engine: AuthorizationEngine | None = None,
        readiness_engine: ReleaseReadinessEngine | None = None,
        release_provider: ReleaseProvider | None = None,
        audit_store: AuditTrailStore | None = None,
        artifact_vault: SqliteArtifactVault | None = None,
        governance_store: SqliteGovernanceStore | None = None,
    ) -> None:
        self.request_service = request_service
        self.artifact_vault = artifact_vault
        self.governance_store = (
            governance_store
            or request_service.governance_store
            or SqliteGovernanceStore(vault=artifact_vault)
        )
        self.auth_engine = auth_engine or AuthorizationEngine()
        self.readiness_engine = readiness_engine or ReleaseReadinessEngine(
            artifact_vault=artifact_vault
        )
        if release_provider is not None:
            self.release_provider: ReleaseProvider = release_provider
        elif (
            settings.GITHUB_TOKEN and settings.GITHUB_TOKEN.get_secret_value().strip()
        ) or settings.is_production:
            self.release_provider = GitHubReleaseProvider()
        else:
            self.release_provider = MockReleaseProvider()
        self.audit_store = audit_store or request_service.audit_store
        self._releases: dict[str, ReleaseExecutionRecord] = {}

    def _format_pull_request_body(
        self,
        request: ApprovalRequest,
        readiness_report: ReleaseReadinessReport,
        commit_sha: str,
    ) -> str:
        """Construct detailed, auditable pull request markdown body."""
        binding = request.artifact_binding
        return (
            "## AgentForge Controlled Release Candidate\n\n"
            f"**Candidate ID:** `{request.release_candidate_id}`\n"
            f"**Approval Request:** `{request.approval_id}`\n"
            f"**Commit SHA:** `{commit_sha}`\n"
            f"**Target Branch:** `{binding.target_branch}`\n\n"
            "### Verification & Audit Summary\n"
            f"- **Readiness Verdict:** `{readiness_report.status.value.upper()}`\n"
            f"- **Approved by:** {len(request.decisions)} reviewer(s)\n"
            f"- **Patch Hash (SHA-256):** `{binding.patch_hash}`\n"
            f"- **Artifact ID:** `{binding.artifact_id or 'N/A'}`\n"
            f"- **Review Hash (SHA-256):** `{binding.review_hash or 'N/A'}`\n\n"
            "### Upstream Traceability\n"
            f"- **Plan ID:** `{request.plan_id or 'N/A'}`\n"
            f"- **Generation ID:** `{request.generation_id or 'N/A'}`\n"
            f"- **Execution ID:** `{request.execution_id or 'N/A'}`\n"
            f"- **Review ID:** `{request.review_id or 'N/A'}`\n\n"
            "---\n"
            "*Notice: AgentForge NEVER automatically merges into default branches. "
            "Human review is required before merging.*\n"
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
        """Authorize, verify, atomically lock, and execute a controlled release."""
        request = self.request_service.get_request(approval_id)
        binding = request.artifact_binding

        # 1. Enforce actor authorization
        try:
            self.auth_engine.enforce_can_release(actor, request)
        except Exception as err:
            raise ReleaseAuthorizationError(
                f"Release authorization rejected: {err}"
            ) from err

        # 2. Enforce immutable binding seal before touching vault/readiness
        if not request.verify_binding_seal():
            raise ArtifactMismatchError(
                "Approval artifact binding integrity seal failed."
            )

        # 3. Resolve exact verified patch & trusted evidence from server vault
        stored_artifact: StoredArtifact | None = None
        if self.artifact_vault is not None and (
            binding.artifact_id is not None or patch_content is None
        ):
            try:
                stored_artifact = self.artifact_vault.get_artifact(
                    repository_id=request.repository_id,
                    artifact_id=binding.artifact_id,
                    candidate_id=(
                        request.release_candidate_id
                        if binding.artifact_id is None
                        else None
                    ),
                    artifact_version=(
                        binding.artifact_version
                        if binding.artifact_id is None
                        else None
                    ),
                    expected_patch_hash=binding.patch_hash,
                    actor=actor,
                )
            except ArtifactVaultError:
                if binding.artifact_id is not None:
                    raise
                if patch_content is None:
                    raise ArtifactMismatchError(
                        "Missing required patch content: cannot release without "
                        "verifying exact approved patch bytes or bound vault artifact."
                    ) from None

        effective_patch_content = patch_content
        effective_plan = plan
        effective_generation = generation_result
        effective_repair = repair_result

        if stored_artifact is not None:
            if effective_patch_content is None:
                effective_patch_content = stored_artifact.patch_content
            else:
                verify_patch_integrity(effective_patch_content, binding.patch_hash)
                if effective_patch_content != stored_artifact.patch_content:
                    raise ArtifactMismatchError(
                        "Submitted patch_content does not match the approved immutable "
                        "artifact in the server-side vault."
                    )
            if effective_plan is None and stored_artifact.evidence.plan is not None:
                effective_plan = stored_artifact.evidence.plan
            if (
                effective_repair is None
                and stored_artifact.evidence.repair_result is not None
            ):
                effective_repair = stored_artifact.evidence.repair_result
            if (
                effective_generation is None
                and stored_artifact.evidence.generation_result is not None
            ):
                effective_generation = stored_artifact.evidence.generation_result

        # 4. Final enforcement boundary: verify exact UTF-8 SHA-256 against binding
        try:
            verified_patch_hash = verify_patch_integrity(
                patch_content=effective_patch_content,
                expected_patch_hash=binding.patch_hash,
            )
        except ArtifactMismatchError as err:
            computed_digest: str | None = (
                compute_patch_sha256(effective_patch_content)
                if isinstance(effective_patch_content, str)
                and effective_patch_content.strip()
                else None
            )
            self.audit_store.append_event(
                approval_id=approval_id,
                actor_id=actor.actor_id,
                action="release_integrity_failed",
                previous_state=request.status.value,
                new_state=request.status.value,
                reason=str(err),
                artifact_hashes={
                    "expected_patch_hash": binding.patch_hash,
                    "computed_patch_hash": computed_digest,
                    "artifact_id": binding.artifact_id,
                },
                metadata={
                    "repository_id": request.repository_id,
                    "candidate_id": request.release_candidate_id,
                    "dry_run": dry_run,
                },
            )
            raise

        if effective_patch_content is None:
            raise ArtifactMismatchError(
                "Missing required patch content after verification."
            )
        verified_patch: str = effective_patch_content

        # 5. Evaluate full 13-point release readiness BEFORE reserving/replaying
        readiness = self.readiness_engine.evaluate(
            request=request,
            repository_path=repository_path,
            plan=effective_plan,
            generation_result=effective_generation,
            verification_report=verification_report,
            review_report=review_report,
            repair_session=repair_session,
            patch_content=verified_patch,
            repair_result=effective_repair,
            artifact_vault=self.artifact_vault,
            actor=actor,
        )
        if not readiness.is_release_ready:
            blockers = "; ".join(readiness.blocking_reasons)
            msg = (
                f"Candidate '{request.release_candidate_id}' is not release ready "
                f"(status: '{readiness.status.value}'). Blockers: {blockers}"
            )
            raise ReleaseNotReadyError(msg)

        # 6. Atomically acquire SQLite lease or handle idempotent replay/conflict
        effective_idem_key = idempotency_key
        if effective_idem_key is None and isinstance(metadata, dict):
            raw_idem = metadata.get("idempotency_key")
            if isinstance(raw_idem, str) and raw_idem.strip():
                effective_idem_key = raw_idem.strip()

        candidate_id = request.release_candidate_id
        short_id = (
            re.sub(r"[^A-Za-z0-9_.-]+", "-", candidate_id[:16]).strip("-") or "rc"
        )
        det_digest = hashlib.sha256(
            f"{request.repository_id}:{approval_id}:{verified_patch_hash}".encode()
        ).hexdigest()[:10]
        deterministic_branch = f"agentforge/rc-{short_id}-{det_digest}"
        planned_branch = (
            custom_branch_name.strip() if custom_branch_name else deterministic_branch
        )

        reservation = self.governance_store.reserve_release(
            repository_id=request.repository_id,
            approval_id=approval_id,
            candidate_id=candidate_id,
            dry_run=dry_run,
            patch_hash=verified_patch_hash,
            artifact_id=binding.artifact_id,
            idempotency_key=effective_idem_key,
            release_branch=planned_branch,
        )

        if reservation.status == ReleaseReservationStatus.REPLAY:
            if reservation.existing_result is None:
                raise ReleaseConflictError(
                    "Idempotent replay reservation is missing stored result."
                )
            prior = reservation.existing_result
            self._releases[prior.release_id] = prior
            self.audit_store.append_event(
                approval_id=approval_id,
                actor_id=actor.actor_id,
                action="release_replayed",
                previous_state=ReleaseStatus.SUCCEEDED.value,
                new_state=ReleaseStatus.SUCCEEDED.value,
                reason="Returning verified idempotent release record.",
                artifact_hashes={
                    "patch_hash": verified_patch_hash,
                    "artifact_id": binding.artifact_id,
                },
                correlation_id=prior.release_id,
                metadata={
                    "repository_id": request.repository_id,
                    "dry_run": dry_run,
                    "release_id": prior.release_id,
                },
            )
            return prior

        release_id = reservation.release_id
        lease_owner = reservation.lease_owner
        release_branch = reservation.release_branch or planned_branch
        target_branch = binding.target_branch

        record_metadata = dict(metadata or {})
        record_metadata["verified_patch_hash"] = verified_patch_hash
        if binding.artifact_id is not None:
            record_metadata["artifact_id"] = binding.artifact_id

        start_time = datetime.now(UTC).isoformat()
        record = ReleaseExecutionRecord(
            release_id=release_id,
            candidate_id=candidate_id,
            approval_id=approval_id,
            repository_id=request.repository_id,
            target_branch=target_branch,
            release_branch=release_branch,
            status=ReleaseStatus.IN_PROGRESS,
            dry_run=dry_run,
            executed_by=actor.actor_id,
            started_at=start_time,
            metadata=record_metadata,
        )
        self._releases[release_id] = record

        # 7. Audit release started
        self.audit_store.append_event(
            approval_id=approval_id,
            actor_id=actor.actor_id,
            action="release_started",
            previous_state=ApprovalStatus.APPROVED.value,
            new_state=ReleaseStatus.IN_PROGRESS.value,
            reason=f"Controlled release initiated (dry_run={dry_run})",
            artifact_hashes={
                "patch_hash": verified_patch_hash,
                "review_hash": binding.review_hash,
                "artifact_id": binding.artifact_id,
            },
            correlation_id=release_id,
            metadata={
                "repository_id": request.repository_id,
                "candidate_id": candidate_id,
                "release_branch": release_branch,
                "target_branch": target_branch,
                "verified_patch_hash": verified_patch_hash,
                "dry_run": dry_run,
            },
        )

        # 8. Dry-run execution (isolated from live release idempotency)
        if dry_run:
            simulated_sha = f"dry_run_{uuid4().hex[:16]}"
            simulated_pr = PullRequestMetadata(
                pr_number=999,
                title=f"Release Candidate: {candidate_id}",
                body=self._format_pull_request_body(request, readiness, simulated_sha),
                source_branch=release_branch,
                target_branch=target_branch,
                pr_url=f"https://github.com/simulated/{request.repository_id}/pull/999",
                is_merged=False,
                is_closed=False,
            )
            record.status = ReleaseStatus.SUCCEEDED
            record.commit_sha = simulated_sha
            record.pull_request = simulated_pr
            record.completed_at = datetime.now(UTC).isoformat()
            self.governance_store.complete_release(
                release_id=release_id,
                lease_owner=lease_owner,
                result=record,
            )

            self.audit_store.append_event(
                approval_id=approval_id,
                actor_id=actor.actor_id,
                action="release_succeeded",
                previous_state=ReleaseStatus.IN_PROGRESS.value,
                new_state=ReleaseStatus.SUCCEEDED.value,
                reason="Simulated dry-run release completed cleanly",
                artifact_hashes={
                    "patch_hash": verified_patch_hash,
                    "review_hash": binding.review_hash,
                    "artifact_id": binding.artifact_id,
                },
                correlation_id=release_id,
                metadata={
                    "repository_id": request.repository_id,
                    "dry_run": True,
                    "commit_sha": simulated_sha,
                    "verified_patch_hash": verified_patch_hash,
                },
            )
            return record

        # 9. Live branch, commit, and PR creation (never auto-merges)
        try:
            effective_msg = (
                commit_message or f"feat(release): apply candidate {candidate_id}"
            )
            pr_title = f"Release Candidate: {candidate_id}"
            commit_sha: str | None = None
            pr_meta: PullRequestMetadata | None = None

            if reservation.is_recovery:
                existing_head = await self.release_provider.find_branch(
                    repository_id=request.repository_id,
                    branch=release_branch,
                )
                if existing_head is not None:
                    commit_sha = (
                        await self.release_provider.verify_branch_matches_patch(
                            repository_id=request.repository_id,
                            branch=release_branch,
                            target_branch=target_branch,
                            patch_content=verified_patch,
                        )
                    )
                    if commit_sha is None:
                        commit_sha = await self.release_provider.commit_changes(
                            repository_id=request.repository_id,
                            branch=release_branch,
                            patch_content=verified_patch,
                            commit_message=effective_msg,
                            author_name="AgentForge Release Operator",
                            author_email="release@agentforge.internal",
                        )
                    record.commit_sha = commit_sha
                    pr_meta = await self.release_provider.find_pull_request(
                        repository_id=request.repository_id,
                        source_branch=release_branch,
                        target_branch=target_branch,
                    )
                    if pr_meta is not None and (pr_meta.is_closed or pr_meta.is_merged):
                        raise ReleaseProviderError(
                            f"Existing pull request #{pr_meta.pr_number} for branch "
                            f"'{release_branch}' is already closed "
                            f"(merged={pr_meta.is_merged}); refusing to reopen or "
                            "create a duplicate pull request."
                        )
                    if pr_meta is None:
                        pr_body = self._format_pull_request_body(
                            request, readiness, commit_sha
                        )
                        pr_meta = await self.release_provider.create_pull_request(
                            repository_id=request.repository_id,
                            title=pr_title,
                            body=pr_body,
                            source_branch=release_branch,
                            target_branch=target_branch,
                        )
                else:
                    await self.release_provider.create_branch(
                        repository_id=request.repository_id,
                        base_branch=target_branch,
                        new_branch=release_branch,
                    )
                    commit_sha = await self.release_provider.commit_changes(
                        repository_id=request.repository_id,
                        branch=release_branch,
                        patch_content=verified_patch,
                        commit_message=effective_msg,
                        author_name="AgentForge Release Operator",
                        author_email="release@agentforge.internal",
                    )
                    record.commit_sha = commit_sha
                    pr_body = self._format_pull_request_body(
                        request, readiness, commit_sha
                    )
                    pr_meta = await self.release_provider.create_pull_request(
                        repository_id=request.repository_id,
                        title=pr_title,
                        body=pr_body,
                        source_branch=release_branch,
                        target_branch=target_branch,
                    )
            else:
                await self.release_provider.create_branch(
                    repository_id=request.repository_id,
                    base_branch=target_branch,
                    new_branch=release_branch,
                )
                commit_sha = await self.release_provider.commit_changes(
                    repository_id=request.repository_id,
                    branch=release_branch,
                    patch_content=verified_patch,
                    commit_message=effective_msg,
                    author_name="AgentForge Release Operator",
                    author_email="release@agentforge.internal",
                )
                record.commit_sha = commit_sha
                pr_body = self._format_pull_request_body(request, readiness, commit_sha)
                pr_meta = await self.release_provider.create_pull_request(
                    repository_id=request.repository_id,
                    title=pr_title,
                    body=pr_body,
                    source_branch=release_branch,
                    target_branch=target_branch,
                )

            record.pull_request = pr_meta
            record.status = ReleaseStatus.SUCCEEDED
            record.completed_at = datetime.now(UTC).isoformat()

            self.governance_store.complete_release(
                release_id=release_id,
                lease_owner=lease_owner,
                result=record,
            )

            self.audit_store.append_event(
                approval_id=approval_id,
                actor_id=actor.actor_id,
                action="release_succeeded",
                previous_state=ReleaseStatus.IN_PROGRESS.value,
                new_state=ReleaseStatus.SUCCEEDED.value,
                reason=(
                    f"Controlled release PR #{pr_meta.pr_number} created successfully"
                ),
                artifact_hashes={
                    "patch_hash": verified_patch_hash,
                    "review_hash": binding.review_hash,
                    "artifact_id": binding.artifact_id,
                },
                correlation_id=release_id,
                metadata={
                    "repository_id": request.repository_id,
                    "pr_number": pr_meta.pr_number,
                    "pr_url": pr_meta.pr_url,
                    "commit_sha": commit_sha,
                    "verified_patch_hash": verified_patch_hash,
                },
            )
            return record

        except ReleaseConflictError:
            raise
        except Exception as err:
            safe_err = redact_secrets(str(err))
            record.status = ReleaseStatus.FAILED
            record.completed_at = datetime.now(UTC).isoformat()
            record.error_message = safe_err
            self.governance_store.fail_release(
                release_id=release_id,
                lease_owner=lease_owner,
                error_message=safe_err,
                failed_record=record,
            )

            self.audit_store.append_event(
                approval_id=approval_id,
                actor_id=actor.actor_id,
                action="release_failed",
                previous_state=ReleaseStatus.IN_PROGRESS.value,
                new_state=ReleaseStatus.FAILED.value,
                reason=f"Release execution failure: {safe_err}",
                artifact_hashes={
                    "patch_hash": verified_patch_hash,
                    "review_hash": binding.review_hash,
                    "artifact_id": binding.artifact_id,
                },
                correlation_id=release_id,
                metadata={
                    "repository_id": request.repository_id,
                    "verified_patch_hash": verified_patch_hash,
                },
            )
            raise ReleaseProviderError(f"Release execution failed: {safe_err}") from err

    def get_release(self, release_id: str) -> ReleaseExecutionRecord | None:
        """Look up release execution record by ID."""
        cached = self._releases.get(release_id)
        if cached is not None:
            return cached
        persisted = self.governance_store.get_release_record(release_id)
        if persisted is not None:
            self._releases[release_id] = persisted
        return persisted

    def list_releases(
        self,
        repository_id: str | None = None,
        status: ReleaseStatus | None = None,
    ) -> list[ReleaseExecutionRecord]:
        """List recorded releases matching filter criteria."""
        combined: dict[str, ReleaseExecutionRecord] = {
            r.release_id: r for r in self.governance_store.list_release_records()
        }
        combined.update(self._releases)

        results: list[ReleaseExecutionRecord] = []
        for r in combined.values():
            if repository_id and r.repository_id != repository_id:
                continue
            if status and r.status != status:
                continue
            results.append(r)
        return results
