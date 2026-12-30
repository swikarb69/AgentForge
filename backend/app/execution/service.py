"""Execution service orchestrating isolated workspace, patch, and test verification."""

import uuid
from pathlib import Path
from typing import Any

from backend.app.core.service_history import (
    list_through_durable_records,
    read_through_durable_record,
    resolve_service_history_store,
)
from backend.app.execution.docker_runner import DockerRunner
from backend.app.execution.models import (
    CreateExecutionRequest,
    ExecutionPolicy,
    ExecutionResult,
    ExecutionStatus,
    PatchApplicationResult,
    VerificationReport,
)
from backend.app.execution.patch_applier import PatchApplier
from backend.app.execution.policy import ExecutionPolicyEnforcer
from backend.app.execution.test_executor import TestExecutor
from backend.app.execution.verification import VerificationEngine
from backend.app.execution.workspace import WorkspaceManager
from backend.app.generation.service import GenerationService


class ExecutionService:
    """Orchestrates end-to-end sandbox execution and verification."""

    def __init__(
        self,
        workspace_manager: WorkspaceManager | None = None,
        patch_applier: PatchApplier | None = None,
        docker_runner: DockerRunner | None = None,
        test_executor: TestExecutor | None = None,
        generation_service: GenerationService | None = None,
        governance_store: Any | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self.workspace_manager = workspace_manager or WorkspaceManager()
        self.patch_applier = patch_applier or PatchApplier()
        self.docker_runner = docker_runner or DockerRunner()
        self.test_executor = test_executor or TestExecutor(
            docker_runner=self.docker_runner
        )
        self.generation_service = generation_service
        self.governance_store = governance_store
        self._default_db_path = db_path
        self._reports: dict[str, VerificationReport] = {}
        self._repo_by_execution_id: dict[str, str] = {}
        self._persisted_ids: set[str] = set()
        self._deleted_ids: set[str] = set()

    def _resolve_store(self, governance_store: Any | None = None) -> Any | None:
        """Resolve explicit, configured, or environment-default SQLite store."""
        active, updated = resolve_service_history_store(
            explicit_store=governance_store,
            configured_store=self.governance_store,
            db_path=self._default_db_path,
        )
        self.governance_store = updated
        return active

    def _persist_report(
        self,
        report: VerificationReport,
        *,
        canonical_repo: str,
        generation_id: str | None = None,
        owner_actor_id: str | None = None,
        governance_store: Any | None = None,
        expected_version: int | None = None,
    ) -> VerificationReport:
        """Persist verification report durably when store enabled and update cache."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None:
            if hasattr(active_store, "save_verification_report"):
                active_store.save_verification_report(
                    report,
                    repository_id=canonical_repo,
                    generation_id=generation_id,
                    owner_actor_id=owner_actor_id,
                    expected_version=expected_version,
                )
                self._persisted_ids.add(report.execution_id)
                self._deleted_ids.discard(report.execution_id)
            elif hasattr(active_store, "record_resource_ownership"):
                active_store.record_resource_ownership(
                    resource_type="execution",
                    resource_id=report.execution_id,
                    repository_ref=canonical_repo,
                    owner_actor_id=owner_actor_id,
                )
        self._repo_by_execution_id[report.execution_id] = canonical_repo
        self._reports[report.execution_id] = report
        return report

    def get_report(
        self,
        execution_id: str,
        *,
        governance_store: Any | None = None,
    ) -> VerificationReport | None:
        """Retrieve stored verification report authoritatively."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(
            active_store, "get_verification_report"
        ):
            return read_through_durable_record(
                execution_id,
                cache=self._reports,
                persisted_ids=self._persisted_ids,
                deleted_ids=self._deleted_ids,
                db_getter=active_store.get_verification_report,
            )
        return self._reports.get(execution_id)

    def get_execution_repository(
        self,
        execution_id: str,
        *,
        governance_store: Any | None = None,
    ) -> str | None:
        """Return canonical repository path recorded for an execution ID."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(active_store, "get_resource_ownership"):
            owned = active_store.get_resource_ownership("execution", execution_id)
            if owned is not None:
                self._repo_by_execution_id[execution_id] = str(owned[0])
                return str(owned[0])
        return self._repo_by_execution_id.get(execution_id)

    def list_reports(
        self,
        *,
        repository_id: str | None = None,
        governance_store: Any | None = None,
    ) -> list[VerificationReport]:
        """List stored verification reports authoritatively."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(
            active_store, "list_verification_reports"
        ):
            return list_through_durable_records(
                cache=self._reports,
                persisted_ids=self._persisted_ids,
                deleted_ids=self._deleted_ids,
                db_lister=lambda: active_store.list_verification_reports(
                    repository_id=repository_id
                ),
                key_fn=lambda rep: rep.execution_id,
                mem_filter_fn=(
                    None
                    if repository_id is None
                    else (
                        lambda rep: (
                            self._repo_by_execution_id.get(rep.execution_id)
                            == repository_id
                        )
                    )
                ),
                evict_stale=repository_id is None,
            )
        items = list(self._reports.values())
        if repository_id is not None:
            return [
                rep
                for rep in items
                if self._repo_by_execution_id.get(rep.execution_id) == repository_id
            ]
        return items

    def delete_report(
        self,
        execution_id: str,
        *,
        governance_store: Any | None = None,
    ) -> bool:
        """Delete a stored verification report."""
        existed_in_mem = execution_id in self._reports
        self._reports.pop(execution_id, None)
        self._repo_by_execution_id.pop(execution_id, None)
        self._persisted_ids.discard(execution_id)
        self._deleted_ids.add(execution_id)
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(
            active_store, "delete_verification_report"
        ):
            return bool(active_store.delete_verification_report(execution_id))
        return existed_in_mem

    async def execute_and_verify(
        self,
        request: CreateExecutionRequest,
        *,
        owner_actor_id: str | None = None,
        governance_store: Any | None = None,
    ) -> VerificationReport:
        """Execute end-to-end sandboxed patch application and verification.

        1. Creates isolated workspace snapshot of repository
        2. Applies proposed changes or patch cleanly
        3. Executes allowed verification profile inside restricted container
        4. Synthesizes outcomes into structured VerificationReport
        5. Cleans up ephemeral workspace
        """
        execution_id = f"exec-{uuid.uuid4().hex[:12]}"
        canonical_repo = str(Path(request.repository_path).resolve())
        self._repo_by_execution_id[execution_id] = canonical_repo
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(
            active_store, "record_resource_ownership"
        ):
            active_store.record_resource_ownership(
                resource_type="execution",
                resource_id=execution_id,
                repository_ref=canonical_repo,
                owner_actor_id=owner_actor_id,
            )
        policy = request.policy or ExecutionPolicy()

        # Validate policy bounds
        policy_errors = ExecutionPolicyEnforcer.validate_policy_bounds(policy)
        if policy_errors:
            exec_res = ExecutionResult(
                execution_id=execution_id,
                status=ExecutionStatus.REJECTED,
                exit_code=126,
                errors=policy_errors,
            )
            report = VerificationEngine.evaluate(
                PatchApplicationResult(success=False, errors=policy_errors),
                exec_res,
            )
            return self._persist_report(
                report,
                canonical_repo=canonical_repo,
                generation_id=request.generation_id,
                owner_actor_id=owner_actor_id,
                governance_store=active_store,
            )

        # Validate target repository exists
        repo_path = Path(request.repository_path).resolve()
        if not repo_path.exists() or not repo_path.is_dir():
            exec_res = ExecutionResult(
                execution_id=execution_id,
                status=ExecutionStatus.FAILED,
                exit_code=1,
                errors=[f"Repository path does not exist: {repo_path}"],
            )
            report = VerificationEngine.evaluate(
                PatchApplicationResult(
                    success=False,
                    errors=[f"Invalid repository directory: {repo_path}"],
                ),
                exec_res,
            )
            return self._persist_report(
                report,
                canonical_repo=canonical_repo,
                generation_id=request.generation_id,
                owner_actor_id=owner_actor_id,
                governance_store=active_store,
            )

        # Resolve generation result if generation_id was supplied
        gen_result = request.generation_result
        if not gen_result and request.generation_id:
            if self.generation_service is not None:
                gen_result = self.generation_service.get_generation(
                    request.generation_id,
                    governance_store=active_store,
                )
            elif active_store is not None and hasattr(
                active_store, "get_generation_result"
            ):
                gen_result = active_store.get_generation_result(request.generation_id)

        # Create ephemeral workspace
        try:
            ws_meta = self.workspace_manager.create_workspace(repo_path)
        except Exception as ws_err:
            exec_res = ExecutionResult(
                execution_id=execution_id,
                status=ExecutionStatus.FAILED,
                exit_code=1,
                errors=[f"Workspace creation failed: {ws_err}"],
            )
            report = VerificationEngine.evaluate(
                PatchApplicationResult(
                    success=False,
                    errors=[f"Workspace isolation failed: {ws_err}"],
                ),
                exec_res,
            )
            return self._persist_report(
                report,
                canonical_repo=canonical_repo,
                generation_id=request.generation_id,
                owner_actor_id=owner_actor_id,
                governance_store=active_store,
            )

        try:
            # Apply patch to workspace
            patch_result = self.patch_applier.apply(
                workspace_path=ws_meta.workspace_path,
                patch_content=request.patch_content,
                generation_result=gen_result,
            )

            if not patch_result.success:
                # Patch application failed - skip test execution
                exec_res = ExecutionResult(
                    execution_id=execution_id,
                    status=ExecutionStatus.FAILED,
                    exit_code=1,
                    workspace_metadata=ws_meta,
                    errors=patch_result.errors,
                )
                report = VerificationEngine.evaluate(patch_result, exec_res)
                return self._persist_report(
                    report,
                    canonical_repo=canonical_repo,
                    generation_id=request.generation_id,
                    owner_actor_id=owner_actor_id,
                    governance_store=active_store,
                )

            # Execute tests inside container sandbox
            exec_res = await self.test_executor.run_tests_async(
                workspace_path=ws_meta.workspace_path,
                profile=request.verification_profile,
                policy=policy,
                execution_id=execution_id,
            )
            exec_res.workspace_metadata = ws_meta

            report = VerificationEngine.evaluate(patch_result, exec_res)
            return self._persist_report(
                report,
                canonical_repo=canonical_repo,
                generation_id=request.generation_id,
                owner_actor_id=owner_actor_id,
                governance_store=active_store,
            )

        finally:
            # Ensure workspace is always cleaned up
            self.workspace_manager.cleanup(ws_meta)
