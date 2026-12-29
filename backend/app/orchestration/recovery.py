"""Workflow recovery, checkpoint integrity, pause, resume, and cancellation."""

import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from backend.app.orchestration.context import WorkflowContext
from backend.app.orchestration.event_bus import WorkflowEventBus
from backend.app.orchestration.events import WorkflowEvent, WorkflowEventType
from backend.app.orchestration.exceptions import (
    ConcurrencyConflictError,
    InvalidWorkflowStateTransitionError,
    WorkflowArtifactIntegrityError,
    WorkflowNotFoundError,
)
from backend.app.orchestration.executor import WorkflowExecutor
from backend.app.orchestration.models import WorkflowRun
from backend.app.orchestration.stage_registry import (
    StageRegistry,
    create_default_stage_registry,
)
from backend.app.orchestration.states import (
    StageStatus,
    StageType,
    WorkflowStatus,
)
from backend.app.orchestration.storage import WorkflowStore
from backend.app.orchestration.transitions import (
    StageStateMachine,
    WorkflowStateMachine,
)

logger = logging.getLogger(__name__)

_HEX_HASH_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
_UNSAFE_STARTUP_STAGES = {
    StageType.CONTROLLED_RELEASE,
}


def verify_artifact_integrity(
    run: WorkflowRun,
    context: WorkflowContext,
    *,
    artifact_vault: Any | None = None,
) -> None:
    """Verify artifact presence and cryptographic integrity for completed stages.

    Raises:
        WorkflowArtifactIntegrityError: If required artifacts are missing,
            malformed, or do not match disk/vault sha256 checksums.
    """
    artifacts = context.artifacts

    for stage_type in run.completed_stages:
        if stage_type == StageType.REPOSITORY_ANALYSIS:
            if not artifacts.repository_analysis_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but repository_analysis_id is missing"
                )
            if artifacts.repository_analysis_hash and not _HEX_HASH_PATTERN.match(
                artifacts.repository_analysis_hash
            ):
                raise WorkflowArtifactIntegrityError(
                    f"Corrupted repository_analysis_hash in '{run.workflow_id}'"
                )

        elif stage_type == StageType.ISSUE_ANALYSIS:
            if not artifacts.issue_analysis_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but issue_analysis_id is missing"
                )
            if artifacts.issue_analysis_hash and not _HEX_HASH_PATTERN.match(
                artifacts.issue_analysis_hash
            ):
                raise WorkflowArtifactIntegrityError(
                    f"Corrupted issue_analysis_hash in '{run.workflow_id}'"
                )

        elif stage_type == StageType.IMPLEMENTATION_PLANNING:
            if not artifacts.implementation_plan_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but implementation_plan_id is missing"
                )
            if artifacts.implementation_plan_hash and not _HEX_HASH_PATTERN.match(
                artifacts.implementation_plan_hash
            ):
                raise WorkflowArtifactIntegrityError(
                    f"Corrupted implementation_plan_hash in '{run.workflow_id}'"
                )

        elif stage_type == StageType.CODE_GENERATION:
            if not artifacts.generation_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but generation_id is missing"
                )
            patch_hash = artifacts.generation_patch_hash
            if not patch_hash or not _HEX_HASH_PATTERN.match(patch_hash):
                raise WorkflowArtifactIntegrityError(
                    f"Invalid patch hash in workflow '{run.workflow_id}' "
                    f"for stage '{stage_type.value}'"
                )
            patch_file_path = context.shared_data.get("patch_path")
            if patch_file_path:
                file_path = Path(patch_file_path)
                if not file_path.is_file():
                    raise WorkflowArtifactIntegrityError(
                        f"Missing patch artifact on disk for "
                        f"'{stage_type.value}': {file_path}"
                    )
                expected_disk_hash = patch_hash
                if (
                    artifacts.repair_patch_hash
                    and artifacts.repair_id
                    and artifacts.repair_id in file_path.name
                ):
                    expected_disk_hash = artifacts.repair_patch_hash
                actual_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
                if actual_hash.lower() != expected_disk_hash.lower():
                    raise WorkflowArtifactIntegrityError(
                        f"Artifact hash mismatch on disk for "
                        f"'{stage_type.value}': expected "
                        f"{expected_disk_hash}, found {actual_hash}"
                    )

            active_patch = context.shared_data.get("active_patch")
            effective_hash = (
                artifacts.repair_patch_hash
                if (
                    StageType.AUTOMATIC_REPAIR in run.completed_stages
                    and artifacts.repair_patch_hash
                )
                else patch_hash
            )
            if isinstance(active_patch, str) and active_patch:
                active_hash = hashlib.sha256(active_patch.encode("utf-8")).hexdigest()
                if active_hash.lower() != effective_hash.lower():
                    raise WorkflowArtifactIntegrityError(
                        f"Active patch hash mismatch in context for "
                        f"'{stage_type.value}': expected {effective_hash}, "
                        f"found {active_hash}"
                    )

            if artifact_vault is not None and artifacts.active_artifact_id:
                try:
                    stored = artifact_vault.get_artifact(
                        repository_id=context.repository_id,
                        artifact_id=artifacts.active_artifact_id,
                    )
                except Exception as exc:
                    raise WorkflowArtifactIntegrityError(
                        f"Missing or corrupted vault artifact "
                        f"'{artifacts.active_artifact_id}' for '{run.workflow_id}': "
                        f"{exc}"
                    ) from exc
                if stored.patch_sha256.lower() != effective_hash.lower():
                    raise WorkflowArtifactIntegrityError(
                        f"Vault artifact hash mismatch for '{run.workflow_id}': "
                        f"expected {effective_hash}, found {stored.patch_sha256}"
                    )
                if (
                    artifacts.active_evidence_digest
                    and stored.evidence_digest != artifacts.active_evidence_digest
                ):
                    raise WorkflowArtifactIntegrityError(
                        f"Vault evidence digest mismatch for '{run.workflow_id}'"
                    )

        elif stage_type == StageType.EXECUTION_VERIFICATION:
            if not artifacts.execution_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but execution_id is missing"
                )

        elif stage_type == StageType.AUTOMATIC_REPAIR:
            if artifacts.repair_id:
                repair_hash = artifacts.repair_patch_hash
                if not repair_hash or not _HEX_HASH_PATTERN.match(repair_hash):
                    raise WorkflowArtifactIntegrityError(
                        f"Invalid repair patch hash in workflow '{run.workflow_id}'"
                    )
                patch_file_path = context.shared_data.get("patch_path")
                if patch_file_path:
                    file_path = Path(patch_file_path)
                    if not file_path.is_file():
                        raise WorkflowArtifactIntegrityError(
                            f"Missing repair patch artifact on disk for "
                            f"'{run.workflow_id}': {file_path}"
                        )
                    if artifacts.repair_id in file_path.name:
                        actual_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
                        if actual_hash.lower() != repair_hash.lower():
                            raise WorkflowArtifactIntegrityError(
                                f"Repair patch hash mismatch on disk: expected "
                                f"{repair_hash}, found {actual_hash}"
                            )

        elif stage_type == StageType.CODE_REVIEW:
            if not artifacts.review_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but review_id is missing"
                )

        elif stage_type == StageType.HUMAN_APPROVAL:
            if not artifacts.approval_id:
                raise WorkflowArtifactIntegrityError(
                    f"Workflow '{run.workflow_id}' completed "
                    f"'{stage_type.value}' but approval_id is missing"
                )


class WorkflowRecoveryManager:
    """Coordinates lifecycle control operations: pause, resume, cancel, recover."""

    def __init__(
        self,
        store: WorkflowStore,
        stage_registry: StageRegistry | None = None,
        executor: WorkflowExecutor | None = None,
        workflow_state_machine: type[WorkflowStateMachine] = WorkflowStateMachine,
        stage_state_machine: type[StageStateMachine] = StageStateMachine,
        event_bus: WorkflowEventBus | None = None,
    ) -> None:
        self.store = store
        self.stage_registry = stage_registry or create_default_stage_registry()
        self.event_bus = event_bus
        self.executor = executor or WorkflowExecutor(
            stage_registry=self.stage_registry,
            workflow_state_machine=workflow_state_machine,
            stage_state_machine=stage_state_machine,
            event_bus=self.event_bus,
            store=self.store,
        )
        self.workflow_sm = workflow_state_machine
        self.stage_sm = stage_state_machine

    def _get_artifact_vault(self) -> Any | None:
        """Resolve configured SqliteArtifactVault from registered stage adapters."""
        registered = {s.stage_type for s in self.stage_registry.list_stages()}
        for stage_type in (
            StageType.HUMAN_APPROVAL,
            StageType.CONTROLLED_RELEASE,
            StageType.CODE_GENERATION,
            StageType.AUTOMATIC_REPAIR,
        ):
            if stage_type not in registered:
                continue
            _, adapter = self.stage_registry.get(stage_type)
            vault = getattr(adapter, "artifact_vault", None)
            if vault is not None:
                return vault
            service = getattr(adapter, "service", None)
            vault = getattr(service, "artifact_vault", None)
            if vault is not None:
                return vault
        return None

    async def _emit(
        self,
        event_type: WorkflowEventType,
        workflow_id: str,
        stage_type: StageType | None = None,
        duration_ms: float | None = None,
        actor: str | None = None,
        payload: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        """Publish workflow event if event bus is configured."""
        if self.event_bus is None:
            return
        await self.event_bus.publish(
            WorkflowEvent(
                event_type=event_type,
                workflow_id=workflow_id,
                stage_type=stage_type,
                duration_ms=duration_ms,
                actor=actor,
                payload=payload or {},
                error=error,
            )
        )

    async def pause(
        self,
        workflow_id: str,
        reason: str = "Workflow paused by operator",
        actor: str = "operator",
    ) -> WorkflowRun:
        """Safely pause an active workflow run."""
        async with self.store.lock(workflow_id):
            item = await self.store.get(workflow_id)
            if item is None:
                raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found")
            run, context = item

            if run.is_terminal:
                raise InvalidWorkflowStateTransitionError(
                    f"Cannot pause workflow '{workflow_id}' in terminal state "
                    f"'{run.status.value}'"
                )
            if run.status == WorkflowStatus.PAUSED:
                return run

            self.workflow_sm.transition(
                run,
                WorkflowStatus.PAUSED,
                reason=reason,
                actor=actor,
            )
            await self.store.save(run, context)
            await self._emit(
                WorkflowEventType.WORKFLOW_PAUSED,
                workflow_id,
                actor=actor,
                payload={"reason": reason},
            )
            logger.info("Paused workflow '%s': %s", workflow_id, reason)
            return run

    async def cancel(
        self,
        workflow_id: str,
        reason: str = "Workflow cancelled by operator",
        actor: str = "operator",
    ) -> WorkflowRun:
        """Cancel an in-flight or waiting workflow run."""
        async with self.store.lock(workflow_id):
            item = await self.store.get(workflow_id)
            if item is None:
                raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found")
            run, context = item

            if run.status == WorkflowStatus.CANCELLED:
                return run
            if run.is_terminal:
                raise InvalidWorkflowStateTransitionError(
                    f"Cannot cancel workflow '{workflow_id}' in terminal state "
                    f"'{run.status.value}'"
                )

            run.cancellation_reason = reason
            if run.status in (
                WorkflowStatus.RUNNING,
                WorkflowStatus.WAITING_FOR_APPROVAL,
            ):
                self.workflow_sm.transition(
                    run,
                    WorkflowStatus.CANCELLING,
                    reason=reason,
                    actor=actor,
                )

            self.workflow_sm.transition(
                run,
                WorkflowStatus.CANCELLED,
                reason=reason,
                actor=actor,
            )

            # Cancel any pending or running stages
            for stage in run.stages.values():
                if stage.status in (
                    StageStatus.PENDING,
                    StageStatus.RUNNING,
                    StageStatus.WAITING,
                ):
                    self.stage_sm.transition(stage, StageStatus.CANCELLED)

            await self.store.save(run, context)
            await self._emit(
                WorkflowEventType.WORKFLOW_CANCELLED,
                workflow_id,
                actor=actor,
                payload={"reason": reason},
            )
            logger.info("Cancelled workflow '%s': %s", workflow_id, reason)
            return run

    async def resume(
        self,
        workflow_id: str,
        actor: str = "operator",
    ) -> WorkflowRun:
        """Resume a paused, queued, or waiting workflow run after integrity checks."""
        async with self.store.lock(workflow_id):
            item = await self.store.get(workflow_id)
            if item is None:
                raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found")
            run, context = item

            if run.is_terminal:
                raise InvalidWorkflowStateTransitionError(
                    f"Cannot resume workflow '{workflow_id}' in terminal state "
                    f"'{run.status.value}'"
                )
            if run.status in (WorkflowStatus.RUNNING, WorkflowStatus.CANCELLING):
                raise ConcurrencyConflictError(
                    f"Workflow '{workflow_id}' is currently active in state "
                    f"'{run.status.value}'"
                )

            # 1. Verify artifact integrity before resuming
            verify_artifact_integrity(
                run,
                context,
                artifact_vault=self._get_artifact_vault(),
            )

            # 2. Transition to RUNNING if PAUSED or WAITING_FOR_APPROVAL
            if run.status in (
                WorkflowStatus.PAUSED,
                WorkflowStatus.WAITING_FOR_APPROVAL,
            ):
                self.workflow_sm.transition(
                    run,
                    WorkflowStatus.RUNNING,
                    reason="Workflow resumed",
                    actor=actor,
                )
                await self.store.save(run, context)
                await self._emit(
                    WorkflowEventType.WORKFLOW_RESUMED,
                    workflow_id,
                    actor=actor,
                )

            # 3. Execute remaining stages
            updated_run = await self.executor.execute(run, context)
            await self.store.save(updated_run, context)
            logger.info(
                "Resumed workflow '%s', now in state '%s'",
                workflow_id,
                updated_run.status.value,
            )
            return updated_run

    async def recover(
        self,
        workflow_id: str,
        actor: str = "recovery_worker",
    ) -> WorkflowRun:
        """Recover an interrupted or crashed workflow run."""
        async with self.store.lock(workflow_id):
            item = await self.store.get(workflow_id)
            if item is None:
                raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found")
            run, context = item

            if run.is_terminal:
                return run

            # 1. Verify artifact integrity
            verify_artifact_integrity(
                run,
                context,
                artifact_vault=self._get_artifact_vault(),
            )

            # 2. Reset interrupted in-flight stage back to PENDING for clean re-run
            for stage in run.stages.values():
                if stage.status == StageStatus.RUNNING:
                    stage.status = StageStatus.PENDING

            # 3. Execute remaining stages
            updated_run = await self.executor.execute(run, context)
            await self.store.save(updated_run, context)
            logger.info(
                "Recovered workflow '%s', concluded in state '%s'",
                workflow_id,
                updated_run.status.value,
            )
            return updated_run

    async def reconcile_interrupted_workflows(
        self,
        actor: str = "startup_reconciliation",
    ) -> list[dict[str, Any]]:
        """Detect and safely reconcile interrupted workflows on startup.

        - Never blindly re-executes stages or unsafe release/execution steps.
        - Respects active unexpired multi-worker locks.
        - Finalizes ``CANCELLING`` -> ``CANCELLED``.
        - Fails workflows interrupted inside ``CONTROLLED_RELEASE`` or with
          corrupted artifacts so manual reconciliation is required.
        - Pauses remaining interrupted ``QUEUED`` / ``RUNNING`` / ``RETRYING``
          workflows cleanly for explicit operator inspection or resume.
        """
        reconciled: list[dict[str, Any]] = []
        interrupted_statuses = (
            WorkflowStatus.RUNNING,
            WorkflowStatus.QUEUED,
            WorkflowStatus.RETRYING,
            WorkflowStatus.CANCELLING,
        )
        seen_ids: set[str] = set()
        candidates: list[WorkflowRun] = []
        for st in interrupted_statuses:
            batch = await self.store.list(limit=1000, offset=0, status=st)
            for wf in batch:
                if wf.workflow_id not in seen_ids:
                    seen_ids.add(wf.workflow_id)
                    candidates.append(wf)

        vault = self._get_artifact_vault()

        for candidate in candidates:
            wf_id = candidate.workflow_id
            if await self.store.has_active_lock(wf_id):
                continue

            await self.store.clear_stale_lock(wf_id)
            async with self.store.lock(wf_id):
                item = await self.store.get(wf_id)
                if item is None:
                    continue
                run, context = item
                if run.status not in interrupted_statuses:
                    continue

                prev_status = run.status.value

                if run.status == WorkflowStatus.CANCELLING:
                    for stage in run.stages.values():
                        if stage.status in (
                            StageStatus.PENDING,
                            StageStatus.RUNNING,
                            StageStatus.WAITING,
                        ):
                            self.stage_sm.transition(stage, StageStatus.CANCELLED)
                    reason = (
                        run.cancellation_reason
                        or "Finalized cancellation during startup reconciliation"
                    )
                    self.workflow_sm.transition(
                        run, WorkflowStatus.CANCELLED, reason=reason, actor=actor
                    )
                    await self.store.save(run, context)
                    await self._emit(
                        WorkflowEventType.WORKFLOW_CANCELLED,
                        wf_id,
                        actor=actor,
                        payload={"reason": reason, "reconciled": True},
                    )
                    reconciled.append(
                        {
                            "workflow_id": wf_id,
                            "previous_status": prev_status,
                            "new_status": run.status.value,
                            "action": "finalized_cancellation",
                        }
                    )
                    continue

                if run.status == WorkflowStatus.QUEUED:
                    reason = (
                        "Interrupted while queued prior to process restart; "
                        "paused safely awaiting explicit resume"
                    )
                    self.workflow_sm.transition(
                        run, WorkflowStatus.PAUSED, reason=reason, actor=actor
                    )
                    await self.store.save(run, context)
                    await self._emit(
                        WorkflowEventType.WORKFLOW_PAUSED,
                        wf_id,
                        actor=actor,
                        payload={"reason": reason, "reconciled": True},
                    )
                    reconciled.append(
                        {
                            "workflow_id": wf_id,
                            "previous_status": prev_status,
                            "new_status": run.status.value,
                            "action": "paused_queued_run",
                        }
                    )
                    continue

                # RUNNING or RETRYING
                running_unsafe = [
                    stage
                    for stage in run.stages.values()
                    if stage.status == StageStatus.RUNNING
                    and stage.stage_type in _UNSAFE_STARTUP_STAGES
                ]
                integrity_error: str | None = None
                try:
                    verify_artifact_integrity(run, context, artifact_vault=vault)
                except WorkflowArtifactIntegrityError as exc:
                    integrity_error = str(exc)

                if running_unsafe or (
                    run.current_stage in _UNSAFE_STARTUP_STAGES
                    and any(
                        s.status == StageStatus.RUNNING
                        and s.stage_type == run.current_stage
                        for s in run.stages.values()
                    )
                ):
                    failed_stage = (
                        running_unsafe[0].stage_type
                        if running_unsafe
                        else run.current_stage
                    )
                    err_reason = (
                        f"Process restarted during unsafe stage "
                        f"'{failed_stage.value if failed_stage else 'unknown'}'; "
                        "manual reconciliation required before release."
                    )
                    for st_obj in run.stages.values():
                        if st_obj.status == StageStatus.RUNNING:
                            self.stage_sm.transition(
                                st_obj, StageStatus.FAILED, error=err_reason
                            )
                    if run.status == WorkflowStatus.RETRYING:
                        self.workflow_sm.transition(
                            run,
                            WorkflowStatus.RUNNING,
                            reason="Reconciling retrying workflow after restart",
                            actor=actor,
                        )
                    run.failed_stage = failed_stage
                    self.workflow_sm.transition(
                        run, WorkflowStatus.FAILED, reason=err_reason, actor=actor
                    )
                    await self.store.save(run, context)
                    await self._emit(
                        WorkflowEventType.WORKFLOW_FAILED,
                        wf_id,
                        stage_type=failed_stage,
                        actor=actor,
                        error=err_reason,
                        payload={"reconciled": True},
                    )
                    reconciled.append(
                        {
                            "workflow_id": wf_id,
                            "previous_status": prev_status,
                            "new_status": run.status.value,
                            "action": "failed_unsafe_interrupted_stage",
                        }
                    )
                    continue

                if integrity_error is not None:
                    for st_obj in run.stages.values():
                        if st_obj.status == StageStatus.RUNNING:
                            self.stage_sm.transition(
                                st_obj, StageStatus.FAILED, error=integrity_error
                            )
                    if run.status == WorkflowStatus.RETRYING:
                        self.workflow_sm.transition(
                            run,
                            WorkflowStatus.RUNNING,
                            reason="Reconciling retrying workflow after restart",
                            actor=actor,
                        )
                    run.failed_stage = run.current_stage
                    self.workflow_sm.transition(
                        run, WorkflowStatus.FAILED, reason=integrity_error, actor=actor
                    )
                    await self.store.save(run, context)
                    await self._emit(
                        WorkflowEventType.WORKFLOW_FAILED,
                        wf_id,
                        stage_type=run.current_stage,
                        actor=actor,
                        error=integrity_error,
                        payload={"reconciled": True},
                    )
                    reconciled.append(
                        {
                            "workflow_id": wf_id,
                            "previous_status": prev_status,
                            "new_status": run.status.value,
                            "action": "failed_integrity_mismatch",
                        }
                    )
                    continue

                # Safe interruption: reset active stage back to PENDING and pause
                for st_obj in run.stages.values():
                    if st_obj.status == StageStatus.RUNNING:
                        st_obj.status = StageStatus.PENDING
                if run.status == WorkflowStatus.RETRYING:
                    self.workflow_sm.transition(
                        run,
                        WorkflowStatus.RUNNING,
                        reason="Reconciling retrying workflow after restart",
                        actor=actor,
                    )
                pause_reason = (
                    "Interrupted by process restart; paused cleanly for explicit "
                    "inspection or resume"
                )
                self.workflow_sm.transition(
                    run, WorkflowStatus.PAUSED, reason=pause_reason, actor=actor
                )
                await self.store.save(run, context)
                await self._emit(
                    WorkflowEventType.WORKFLOW_PAUSED,
                    wf_id,
                    actor=actor,
                    payload={"reason": pause_reason, "reconciled": True},
                )
                reconciled.append(
                    {
                        "workflow_id": wf_id,
                        "previous_status": prev_status,
                        "new_status": run.status.value,
                        "action": "paused_interrupted_run",
                    }
                )

        return reconciled
