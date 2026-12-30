"""Service adapters integrating Sprints 1-8 engines into the orchestration pipeline."""

import hashlib
import inspect
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from backend.app.approval.artifact_vault import (
    ArtifactEvidence,
    ArtifactProvenance,
    ArtifactType,
    SqliteArtifactVault,
)
from backend.app.approval.identity import UserIdentity
from backend.app.approval.models import (
    ApprovalRole,
    ApprovalStatus,
    ArtifactBinding,
)
from backend.app.approval.service import ApprovalService
from backend.app.core.config import settings
from backend.app.debugging.models import (
    RepairConfiguration,
    RepairRequest,
    RepairState,
)
from backend.app.debugging.service import DebuggingService
from backend.app.execution.models import (
    CreateExecutionRequest,
    ExecutionPolicy,
    VerificationProfile,
)
from backend.app.execution.service import ExecutionService
from backend.app.generation.models import (
    CreateGenerationRequest,
    GenerationStatus,
)
from backend.app.generation.service import GenerationService
from backend.app.issue.service import IssueContextBuilder
from backend.app.orchestration.context import WorkflowContext
from backend.app.orchestration.stages import (
    StageInput,
    StageOutput,
    WorkflowStageAdapter,
)
from backend.app.orchestration.states import StageStatus, StageType
from backend.app.planning.models import PlanStatus
from backend.app.planning.service import PlanningEngine
from backend.app.repository.analyzer import RepositoryAnalyzer
from backend.app.review.models import ReviewRequest, ReviewStatus
from backend.app.review.service import ReviewService

logger = logging.getLogger(__name__)


def _compute_sha256(data: str | bytes) -> str:
    """Compute standard SHA-256 hex digest for artifact content."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _serialize_model(obj: Any) -> dict[str, Any] | None:
    """Serialize a Pydantic model or dictionary cleanly for vault evidence."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        dumped: dict[str, Any] = obj.model_dump(mode="json")
        return dumped
    return None


def _build_repair_evidence(repair_res: Any) -> dict[str, Any] | None:
    """Extract structured file_changes/patch_content from a DebuggingSession."""
    if repair_res is None:
        return None
    if isinstance(repair_res, dict) and (
        "changes" in repair_res or "file_changes" in repair_res
    ):
        return repair_res

    attempts = getattr(repair_res, "attempts", []) or []
    changes_payload: list[dict[str, Any]] = []
    for attempt in reversed(attempts):
        proposal = getattr(attempt, "proposal", None)
        if proposal is None:
            continue
        file_changes = getattr(proposal, "file_changes", []) or []
        if file_changes:
            for fc in file_changes:
                if hasattr(fc, "model_dump"):
                    changes_payload.append(fc.model_dump(mode="json"))
                elif isinstance(fc, dict):
                    changes_payload.append(fc)
            break

    return {
        "repair_id": getattr(repair_res, "repair_id", None),
        "changes": changes_payload,
        "patch_content": getattr(repair_res, "final_patch", None),
    }


def _persist_stage_artifact(
    vault: SqliteArtifactVault,
    stage_input: StageInput,
    *,
    patch_content: str,
    artifact_type: ArtifactType,
    source_stage: str,
    parent_artifact_id: str | None = None,
    provider_type: str | None = None,
) -> tuple[str, int, str]:
    """Store verified generation or repair patch and evidence in ArtifactVault."""
    plan = stage_input.context.shared_data.get("implementation_plan")
    gen_res = stage_input.context.shared_data.get("generation_result")
    rep_ev = stage_input.context.shared_data.get("repair_evidence") or (
        _build_repair_evidence(stage_input.context.shared_data.get("repair_result"))
        if artifact_type == ArtifactType.REPAIRED_PATCH
        else None
    )
    authorized: list[str] = []
    if plan is not None:
        for attr in ("files_to_modify", "files_to_create"):
            for item in getattr(plan, attr, []) or []:
                p = getattr(item, "path", None)
                if p:
                    authorized.append(str(p))

    evidence = ArtifactEvidence(
        plan=_serialize_model(plan),
        generation_result=_serialize_model(gen_res),
        repair_result=rep_ev,
        authorized_files=authorized,
        plan_id=stage_input.context.artifacts.implementation_plan_id,
        plan_hash=stage_input.context.artifacts.implementation_plan_hash,
        generation_id=stage_input.context.artifacts.generation_id,
        repair_id=stage_input.context.artifacts.repair_id,
    )
    provenance = ArtifactProvenance(
        source_stage=source_stage,
        created_by="system-orchestrator",
        workflow_id=stage_input.workflow_id,
        parent_artifact_id=parent_artifact_id,
        provider_type=provider_type,
    )
    stored = vault.store_patch_artifact(
        repository_id=stage_input.context.repository_id,
        candidate_id=f"rc-{stage_input.workflow_id[:8]}",
        patch_content=patch_content,
        artifact_type=artifact_type,
        evidence=evidence,
        provenance=provenance,
        owner_id="operator",
        allowed_readers=["release_operator", "approver", "approver_1"],
    )
    return stored.artifact_id, stored.artifact_version, stored.evidence_digest


def _safe_artifact_file_path(root_dir: Path, artifact_id: str, ext: str) -> Path:
    """Resolve a single-segment artifact file strictly inside ``root_dir``."""
    clean_id = artifact_id.strip()
    if (
        not clean_id
        or "\x00" in clean_id
        or "/" in clean_id
        or "\\" in clean_id
        or ":" in clean_id
        or ".." in Path(clean_id).parts
        or clean_id in (".", "..")
    ):
        raise ValueError(f"Unsafe artifact identifier rejected: {artifact_id!r}")
    root_resolved = root_dir.resolve()
    candidate = root_dir / f"{clean_id}{ext}"
    if candidate.is_symlink():
        raise ValueError(f"Symlink artifact path rejected: {candidate}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved.parent != root_resolved:
        raise ValueError(f"Artifact path escapes authorized directory: {candidate}")
    return candidate


def _write_patch_atomically(
    target_path: Path, patch_content: str, *, authorized_root: Path | None = None
) -> Path:
    """Atomically persist patch bytes without modifying existing file until complete."""
    if authorized_root is not None:
        root_resolved = authorized_root.resolve()
        if target_path.is_symlink():
            raise ValueError(f"Symlink artifact path rejected: {target_path}")
        resolved_target = target_path.resolve()
        if (
            not resolved_target.is_relative_to(root_resolved)
            or resolved_target.parent != root_resolved
        ):
            raise ValueError(
                f"Artifact write path escapes authorized root: {target_path}"
            )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(patch_content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target_path


def _resolve_active_patch(
    context: WorkflowContext,
    *,
    artifact_vault: SqliteArtifactVault | None = None,
) -> str:
    """Resolve current active patch content across memory, vault, and storage.

    Prioritizes:
    1. context.shared_data["active_patch"]
    2. Durable SqliteArtifactVault when active_artifact_id is present
    3. Repaired patch from repair artifact file or repair_result in shared_data
    4. Generated patch from generation artifact file or generation_result in shared_data
    """
    # 1. Ephemeral shared data
    active = context.shared_data.get("active_patch")
    if active and isinstance(active, str) and active.strip():
        return str(active)

    # 2. Durable server-side vault
    if artifact_vault is not None and context.artifacts.active_artifact_id:
        try:
            stored = artifact_vault.get_artifact(
                repository_id=context.repository_id,
                artifact_id=context.artifacts.active_artifact_id,
            )
            if stored.patch_content and stored.patch_content.strip():
                return str(stored.patch_content)
        except Exception as exc:
            logger.warning(
                "Could not resolve active vault artifact %s: %s",
                context.artifacts.active_artifact_id,
                exc,
            )

    # 2. Repair artifacts / result
    repair_id = context.artifacts.repair_id
    if repair_id:
        repair_res = context.shared_data.get("repair_result")
        if repair_res and getattr(repair_res, "final_patch", None):
            return str(repair_res.final_patch)

        # Check disk artifacts for repair inside configured REPAIR_ARTIFACT_DIR
        repair_root = Path(settings.REPAIR_ARTIFACT_DIR)
        for ext in (".patch", ".diff"):
            try:
                candidate_path = _safe_artifact_file_path(repair_root, repair_id, ext)
            except ValueError as exc:
                logger.warning("Rejected unsafe repair artifact path: %s", exc)
                continue
            if candidate_path.exists():
                try:
                    return candidate_path.read_text(encoding="utf-8")
                except Exception as exc:
                    logger.warning(
                        "Could not read repair patch artifact %s: %s",
                        candidate_path,
                        exc,
                    )

    # 3. Generation artifacts / result
    gen_id = context.artifacts.generation_id
    if gen_id:
        gen_res = context.shared_data.get("generation_result")
        if gen_res and getattr(gen_res, "patch_content", None):
            return str(gen_res.patch_content)

        # Check disk artifacts for generation inside configured GENERATION_ARTIFACT_DIR
        gen_root = Path(settings.GENERATION_ARTIFACT_DIR)
        for ext in (".patch", ".diff"):
            try:
                candidate_path = _safe_artifact_file_path(gen_root, gen_id, ext)
            except ValueError as exc:
                logger.warning("Rejected unsafe generation artifact path: %s", exc)
                continue
            if candidate_path.exists():
                try:
                    return candidate_path.read_text(encoding="utf-8")
                except Exception as exc:
                    logger.warning(
                        "Could not read generation patch artifact %s: %s",
                        candidate_path,
                        exc,
                    )

    return ""


async def _resolve_actor(
    identity_provider: Any,
    actor_id: str,
    default_role: ApprovalRole,
    display_name: str,
    repository_id: str | None = None,
) -> UserIdentity:
    """Resolve actor from identity provider; fail closed in production/OIDC mode."""
    from backend.app.approval.exceptions import IdentityVerificationError
    from backend.app.core.config import settings

    actor: UserIdentity | None = None
    if identity_provider and hasattr(identity_provider, "get_identity"):
        try:
            res = identity_provider.get_identity(actor_id)
            if inspect.isawaitable(res):
                resolved = await res
                if isinstance(resolved, UserIdentity):
                    actor = resolved
            elif isinstance(res, UserIdentity):
                actor = res
        except Exception as exc:
            if settings.is_production or settings.OIDC_ENABLED:
                raise IdentityVerificationError(
                    f"Cannot resolve actor '{actor_id}' in production/OIDC mode."
                ) from exc
            logger.debug("Failed resolving identity for '%s', using fallback", actor_id)
    if not actor:
        if settings.is_production or settings.OIDC_ENABLED:
            raise IdentityVerificationError(
                f"Actor '{actor_id}' could not be verified by identity provider."
            )
        repo_perms = (
            {repository_id: ["read", "write", "approve", "release"]}
            if repository_id
            else {}
        )
        actor = UserIdentity(
            actor_id=actor_id,
            username=actor_id,
            display_name=display_name,
            roles=[default_role, ApprovalRole.ADMIN],
            repository_permissions=repo_perms,
        )
    return actor


class RepositoryAnalysisAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 1 Repository Intelligence scanner and indexer."""

    def __init__(self, analyzer: RepositoryAnalyzer | None = None) -> None:
        self.analyzer = analyzer or RepositoryAnalyzer()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Scan repository filesystem, generate symbols and index."""
        try:
            repo_info = self.analyzer.analyze(stage_input.repository_path)
            total_symbols = len(repo_info.symbols)
            total_chunks = len(repo_info.chunks)
            summary_str = (
                f"{repo_info.root_path}:{repo_info.total_files}:{total_symbols}"
            )
            digest = _compute_sha256(summary_str)

            stage_input.context.artifacts.repository_analysis_id = str(
                repo_info.root_path
            )
            stage_input.context.artifacts.repository_analysis_hash = digest
            stage_input.context.shared_data["repository_info"] = repo_info

            summary = {
                "total_files": repo_info.total_files,
                "total_symbols": total_symbols,
                "total_chunks": total_chunks,
                "language_distribution": repo_info.language_counts,
                "analysis_hash": digest,
            }
            stage_input.context.record_stage_output(
                StageType.REPOSITORY_ANALYSIS, summary
            )

            return StageOutput(
                stage_type=StageType.REPOSITORY_ANALYSIS,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[str(repo_info.root_path)],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Repository analysis failed: %s", exc)
            return StageOutput(
                stage_type=StageType.REPOSITORY_ANALYSIS,
                status=StageStatus.FAILED,
                error=f"Repository analysis failed: {exc}",
            )


class IssueAnalysisAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 2 Issue Intelligence parser and matcher."""

    def __init__(self, builder: IssueContextBuilder | None = None) -> None:
        self.builder = builder or IssueContextBuilder()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Extract requirements, acceptance criteria, and map code references."""
        try:
            title = stage_input.issue_reference.strip()
            desc = ""
            if "description" in stage_input.extra_inputs:
                desc = str(stage_input.extra_inputs["description"]).strip()

            issue_ctx = self.builder.build_context(
                repository_path=stage_input.repository_path,
                title=title,
                description=desc,
                issue_id=f"ISSUE-{stage_input.workflow_id[:8]}",
            )

            analysis = issue_ctx.analysis
            analysis_json = analysis.model_dump_json()
            digest = _compute_sha256(analysis_json)

            stage_input.context.artifacts.issue_analysis_id = analysis.issue.id
            stage_input.context.artifacts.issue_analysis_hash = digest
            stage_input.context.shared_data["issue_context"] = issue_ctx

            summary = {
                "issue_id": analysis.issue.id,
                "requirements_count": len(analysis.requirements),
                "criteria_count": len(analysis.acceptance_criteria),
                "relevant_files_count": len(issue_ctx.relevant_files),
                "is_ambiguous": analysis.is_ambiguous,
                "analysis_hash": digest,
            }
            stage_input.context.record_stage_output(StageType.ISSUE_ANALYSIS, summary)

            return StageOutput(
                stage_type=StageType.ISSUE_ANALYSIS,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[analysis.issue.id],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Issue analysis failed: %s", exc)
            return StageOutput(
                stage_type=StageType.ISSUE_ANALYSIS,
                status=StageStatus.FAILED,
                error=f"Issue analysis failed: {exc}",
            )


class ImplementationPlanningAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 3 Implementation Planning engine."""

    def __init__(self, engine: PlanningEngine | None = None) -> None:
        self.engine = engine or PlanningEngine()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Construct deterministic task plan and risk assessment."""
        try:
            title = stage_input.issue_reference.strip()
            desc = ""
            if "description" in stage_input.extra_inputs:
                desc = str(stage_input.extra_inputs["description"]).strip()

            plan = self.engine.create_plan(
                repository_path=stage_input.repository_path,
                title=title,
                description=desc,
                issue_id=stage_input.context.artifacts.issue_analysis_id,
            )

            if plan.status == PlanStatus.BLOCKED:
                err_msg = f"Implementation plan is blocked: {plan.validation.errors}"
                return StageOutput(
                    stage_type=StageType.IMPLEMENTATION_PLANNING,
                    status=StageStatus.FAILED,
                    error=err_msg,
                )

            plan_json = plan.model_dump_json()
            digest = _compute_sha256(plan_json)

            stage_input.context.artifacts.implementation_plan_id = plan.id
            stage_input.context.artifacts.implementation_plan_hash = digest
            stage_input.context.shared_data["implementation_plan"] = plan

            summary = {
                "plan_id": plan.id,
                "tasks_count": len(plan.tasks),
                "files_to_modify": plan.files_to_modify,
                "files_to_create": plan.files_to_create,
                "risks_count": len(plan.risks),
                "plan_hash": digest,
            }
            stage_input.context.record_stage_output(
                StageType.IMPLEMENTATION_PLANNING, summary
            )

            return StageOutput(
                stage_type=StageType.IMPLEMENTATION_PLANNING,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[plan.id],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Implementation planning failed: %s", exc)
            return StageOutput(
                stage_type=StageType.IMPLEMENTATION_PLANNING,
                status=StageStatus.FAILED,
                error=f"Implementation planning failed: {exc}",
            )


class CodeGenerationAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 4 Code Generation and patch validation engine."""

    def __init__(
        self,
        service: GenerationService | None = None,
        artifact_vault: SqliteArtifactVault | None = None,
    ) -> None:
        self.service = service or GenerationService()
        self.artifact_vault = artifact_vault

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Synthesize source changes and build validated unified patch."""
        try:
            plan = stage_input.context.shared_data.get("implementation_plan")
            req = CreateGenerationRequest(
                repository_path=str(stage_input.repository_path),
                plan=plan,
                issue_id=stage_input.context.artifacts.issue_analysis_id,
                description=stage_input.issue_reference or "",
            )

            gen_result = await self.service.generate_code(req)

            if (
                gen_result.status != GenerationStatus.VALIDATED
                or not gen_result.validation.valid
            ):
                err_msg = (
                    "; ".join(gen_result.errors)
                    if gen_result.errors
                    else f"Code generation returned status {gen_result.status.value}"
                )
                return StageOutput(
                    stage_type=StageType.CODE_GENERATION,
                    status=StageStatus.FAILED,
                    error=err_msg,
                )

            digest = _compute_sha256(gen_result.patch_content)
            stage_input.context.artifacts.generation_id = gen_result.generation_id
            stage_input.context.artifacts.generation_patch_hash = digest
            stage_input.context.shared_data["generation_result"] = gen_result
            stage_input.context.shared_data["active_patch"] = gen_result.patch_content
            if gen_result.patch_file_path:
                stage_input.context.shared_data["patch_path"] = str(
                    gen_result.patch_file_path
                )

            if self.artifact_vault is not None and gen_result.patch_content.strip():
                art_id, art_ver, ev_digest = _persist_stage_artifact(
                    self.artifact_vault,
                    stage_input,
                    patch_content=gen_result.patch_content,
                    artifact_type=ArtifactType.GENERATED_PATCH,
                    source_stage="code_generation",
                    provider_type=gen_result.provider_type,
                )
                stage_input.context.artifacts.active_artifact_id = art_id
                stage_input.context.artifacts.active_artifact_version = art_ver
                stage_input.context.artifacts.active_evidence_digest = ev_digest

            summary = {
                "generation_id": gen_result.generation_id,
                "files_changed_count": len(gen_result.changes),
                "patch_hash": digest,
                "files_changed": [c.path for c in gen_result.changes],
            }
            stage_input.context.record_stage_output(StageType.CODE_GENERATION, summary)

            return StageOutput(
                stage_type=StageType.CODE_GENERATION,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[gen_result.generation_id],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Code generation failed: %s", exc)
            return StageOutput(
                stage_type=StageType.CODE_GENERATION,
                status=StageStatus.FAILED,
                error=f"Code generation failed: {exc}",
            )


class ExecutionVerificationAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 5 Isolated Execution and Verification engine."""

    def __init__(self, service: ExecutionService | None = None) -> None:
        self.service = service or ExecutionService()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Apply patch in ephemeral sandbox and execute test verification."""
        try:
            active_patch = _resolve_active_patch(stage_input.context)
            exec_req = CreateExecutionRequest(
                repository_path=str(stage_input.repository_path),
                patch_content=active_patch,
                verification_profile=VerificationProfile.PYTHON_UNIT_TESTS,
                policy=ExecutionPolicy(timeout_seconds=120),
            )

            report = await self.service.execute_and_verify(exec_req)
            v_hash = _compute_sha256(
                f"{report.execution_id}:{report.verification_passed}:"
                f"{report.patch_applied}"
            )
            stage_input.context.artifacts.execution_id = report.execution_id
            stage_input.context.artifacts.execution_verification_hash = v_hash
            stage_input.context.shared_data["verification_report"] = report

            passed = report.verification_passed
            summary = {
                "execution_id": report.execution_id,
                "verification_passed": passed,
                "tests_executed": report.tests_executed,
                "patch_applied": report.patch_applied,
                "verification_hash": v_hash,
                "failures_count": len(report.failures),
            }
            stage_input.context.record_stage_output(
                StageType.EXECUTION_VERIFICATION, summary
            )

            if not passed:
                if stage_input.configuration.auto_repair_enabled:
                    # Proceed to repair stage
                    return StageOutput(
                        stage_type=StageType.EXECUTION_VERIFICATION,
                        status=StageStatus.COMPLETED,
                        produced_artifact_ids=[report.execution_id],
                        summary=summary,
                        requires_repair=True,
                    )
                return StageOutput(
                    stage_type=StageType.EXECUTION_VERIFICATION,
                    status=StageStatus.FAILED,
                    produced_artifact_ids=[report.execution_id],
                    summary=summary,
                    error=f"Verification failed: {report.failures}",
                )

            return StageOutput(
                stage_type=StageType.EXECUTION_VERIFICATION,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[report.execution_id],
                summary=summary,
                requires_repair=False,
            )
        except Exception as exc:
            logger.exception("Execution verification failed: %s", exc)
            return StageOutput(
                stage_type=StageType.EXECUTION_VERIFICATION,
                status=StageStatus.FAILED,
                error=f"Execution verification failed: {exc}",
            )


class AutomaticRepairAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 6 Automatic Debugging and Repair loop."""

    def __init__(
        self,
        service: DebuggingService | None = None,
        artifact_vault: SqliteArtifactVault | None = None,
    ) -> None:
        self.service = service or DebuggingService()
        self.artifact_vault = artifact_vault

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Diagnose root cause and execute bounded repair if verification failed."""
        try:
            report = stage_input.context.shared_data.get("verification_report")
            if report and report.verification_passed:
                return StageOutput(
                    stage_type=StageType.AUTOMATIC_REPAIR,
                    status=StageStatus.SKIPPED,
                    should_skip=True,
                    skip_reason="Execution verification succeeded; no repairs needed.",
                )

            if not stage_input.configuration.auto_repair_enabled:
                return StageOutput(
                    stage_type=StageType.AUTOMATIC_REPAIR,
                    status=StageStatus.SKIPPED,
                    should_skip=True,
                    skip_reason="Automatic repair is disabled in configuration.",
                )

            if not report:
                return StageOutput(
                    stage_type=StageType.AUTOMATIC_REPAIR,
                    status=StageStatus.FAILED,
                    error="Cannot execute repair: missing execution report.",
                )

            plan = stage_input.context.shared_data.get("implementation_plan")
            repair_req = RepairRequest(
                repository_path=str(stage_input.repository_path),
                execution_id=report.execution_id,
                generation_id=stage_input.context.artifacts.generation_id,
                plan_id=stage_input.context.artifacts.implementation_plan_id,
                config=RepairConfiguration(
                    max_attempts=stage_input.stage.metadata.get(
                        "max_repair_attempts", 3
                    )
                ),
            )

            repair_res = await self.service.start_repair(
                repair_req,
                plan=plan,
                initial_report=report,
            )
            stage_input.context.artifacts.repair_id = repair_res.repair_id
            stage_input.context.shared_data["repair_result"] = repair_res

            if repair_res.current_state != RepairState.SUCCEEDED:
                return StageOutput(
                    stage_type=StageType.AUTOMATIC_REPAIR,
                    status=StageStatus.FAILED,
                    produced_artifact_ids=[repair_res.repair_id],
                    error=(
                        f"Automatic repair could not resolve defect. "
                        f"State: {repair_res.current_state.value}"
                    ),
                )

            if repair_res.final_patch:
                patch_hash = _compute_sha256(repair_res.final_patch)
                stage_input.context.artifacts.repair_patch_hash = patch_hash
                stage_input.context.shared_data["active_patch"] = repair_res.final_patch
                repair_evidence = _build_repair_evidence(repair_res)
                stage_input.context.shared_data["repair_evidence"] = repair_evidence
                if self.artifact_vault is not None:
                    art_id, art_ver, ev_digest = _persist_stage_artifact(
                        self.artifact_vault,
                        stage_input,
                        patch_content=repair_res.final_patch,
                        artifact_type=ArtifactType.REPAIRED_PATCH,
                        source_stage="automatic_repair",
                        parent_artifact_id=(
                            stage_input.context.artifacts.active_artifact_id
                        ),
                    )
                    stage_input.context.artifacts.active_artifact_id = art_id
                    stage_input.context.artifacts.active_artifact_version = art_ver
                    stage_input.context.artifacts.active_evidence_digest = ev_digest
                try:
                    rep_dir = Path(settings.REPAIR_ARTIFACT_DIR)
                    rep_path = _safe_artifact_file_path(
                        rep_dir, repair_res.repair_id, ".patch"
                    )
                    _write_patch_atomically(
                        rep_path, repair_res.final_patch, authorized_root=rep_dir
                    )
                    stage_input.context.shared_data["patch_path"] = str(rep_path)
                except Exception as exc:
                    logger.warning("Failed saving repair patch artifact: %s", exc)

            if repair_res.attempts:
                last_exec = repair_res.attempts[-1].execution_report
                if last_exec and last_exec.verification_passed:
                    stage_input.context.shared_data["verification_report"] = last_exec
                    stage_input.context.artifacts.execution_id = last_exec.execution_id
                    stage_input.context.artifacts.execution_verification_hash = (
                        _compute_sha256(
                            f"{last_exec.execution_id}:{last_exec.verification_passed}:"
                            f"{last_exec.patch_applied}"
                        )
                    )

            summary = {
                "repair_id": repair_res.repair_id,
                "current_state": repair_res.current_state.value,
                "attempts_count": len(repair_res.attempts),
                "repair_patch_hash": (stage_input.context.artifacts.repair_patch_hash),
            }
            stage_input.context.record_stage_output(StageType.AUTOMATIC_REPAIR, summary)

            return StageOutput(
                stage_type=StageType.AUTOMATIC_REPAIR,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[repair_res.repair_id],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Automatic repair failed: %s", exc)
            return StageOutput(
                stage_type=StageType.AUTOMATIC_REPAIR,
                status=StageStatus.FAILED,
                error=f"Automatic repair failed: {exc}",
            )


class CodeReviewAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 7 Code Review and Quality Assurance engine."""

    def __init__(self, service: ReviewService | None = None) -> None:
        self.service = service or ReviewService()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Inspect proposed changes for security, architectural, and quality defects."""
        try:
            if not stage_input.configuration.review_enabled:
                return StageOutput(
                    stage_type=StageType.CODE_REVIEW,
                    status=StageStatus.SKIPPED,
                    should_skip=True,
                    skip_reason="Code review is disabled in configuration.",
                )

            plan = stage_input.context.shared_data.get("implementation_plan")
            ver_report = stage_input.context.shared_data.get("verification_report")
            repair_res = stage_input.context.shared_data.get("repair_result")

            rev_req = ReviewRequest(
                review_id=f"rev-{stage_input.workflow_id[:8]}",
                repository_path=str(stage_input.repository_path),
                generation_id=stage_input.context.artifacts.generation_id,
                execution_id=stage_input.context.artifacts.execution_id,
                repair_id=stage_input.context.artifacts.repair_id,
                plan_id=stage_input.context.artifacts.implementation_plan_id,
                issue_id=stage_input.context.artifacts.issue_analysis_id,
                patch_content=_resolve_active_patch(stage_input.context) or None,
            )

            review_report = await self.service.create_review(
                request=rev_req,
                plan=plan,
                verification_report=ver_report,
                repair_result=repair_res,
            )

            rep_hash = _compute_sha256(
                f"{review_report.review_id}:{review_report.status.value}:"
                f"{review_report.summary.critical_count}"
            )
            stage_input.context.artifacts.review_id = review_report.review_id
            stage_input.context.artifacts.review_hash = rep_hash
            stage_input.context.shared_data["review_report"] = review_report

            summary = {
                "review_id": review_report.review_id,
                "status": review_report.status.value,
                "total_findings": len(review_report.findings),
                "critical_findings": review_report.summary.critical_count,
                "high_findings": review_report.summary.high_count,
                "quality_score": review_report.summary.quality_score,
                "review_hash": rep_hash,
            }
            stage_input.context.record_stage_output(StageType.CODE_REVIEW, summary)

            # Block progression if review detected critical findings or is blocked
            if (
                review_report.summary.critical_count > 0
                or review_report.status == ReviewStatus.BLOCKED
            ):
                return StageOutput(
                    stage_type=StageType.CODE_REVIEW,
                    status=StageStatus.FAILED,
                    produced_artifact_ids=[review_report.review_id],
                    summary=summary,
                    error=(
                        "Code review blocked progression: "
                        f"{review_report.summary.critical_count} "
                        "critical findings detected."
                    ),
                )

            return StageOutput(
                stage_type=StageType.CODE_REVIEW,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[review_report.review_id],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Code review failed: %s", exc)
            return StageOutput(
                stage_type=StageType.CODE_REVIEW,
                status=StageStatus.FAILED,
                error=f"Code review failed: {exc}",
            )


class HumanApprovalAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 8 Human Authorization engine and checkpoints."""

    def __init__(self, service: ApprovalService | None = None) -> None:
        self.service = service or ApprovalService()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Create or query human approval request and enforce signoff boundary."""
        try:
            approval_id = stage_input.context.artifacts.approval_id

            if not approval_id:
                # Ensure active validated patch is stored in the trusted vault
                active_patch = _resolve_active_patch(
                    stage_input.context,
                    artifact_vault=getattr(self.service, "artifact_vault", None),
                )
                is_repaired = bool(
                    stage_input.context.artifacts.repair_patch_hash
                    and active_patch
                    and _compute_sha256(active_patch)
                    == stage_input.context.artifacts.repair_patch_hash
                )
                art_id = stage_input.context.artifacts.active_artifact_id
                art_ver = stage_input.context.artifacts.active_artifact_version
                ev_digest = stage_input.context.artifacts.active_evidence_digest

                if (
                    active_patch
                    and getattr(self.service, "artifact_vault", None) is not None
                ):
                    # Ensure artifact exists inside this ApprovalService's vault
                    vault = self.service.artifact_vault
                    stored_in_vault = False
                    if art_id is not None:
                        try:
                            vault.get_artifact(
                                repository_id=stage_input.context.repository_id,
                                artifact_id=art_id,
                            )
                            stored_in_vault = True
                        except Exception:
                            stored_in_vault = False
                    if not stored_in_vault:
                        art_id, art_ver, ev_digest = _persist_stage_artifact(
                            vault,
                            stage_input,
                            patch_content=active_patch,
                            artifact_type=(
                                ArtifactType.REPAIRED_PATCH
                                if is_repaired
                                else ArtifactType.GENERATED_PATCH
                            ),
                            source_stage="human_approval_binding",
                        )
                        stage_input.context.artifacts.active_artifact_id = art_id
                        stage_input.context.artifacts.active_artifact_version = art_ver
                        stage_input.context.artifacts.active_evidence_digest = ev_digest

                # Create fresh approval request
                patch_hash = stage_input.context.get_effective_patch_hash() or (
                    "0" * 64
                )
                binding = ArtifactBinding(
                    patch_hash=patch_hash,
                    review_id=stage_input.context.artifacts.review_id,
                    review_hash=stage_input.context.artifacts.review_hash,
                    verification_id=stage_input.context.artifacts.execution_id,
                    verification_hash=(
                        stage_input.context.artifacts.execution_verification_hash
                    ),
                    plan_id=stage_input.context.artifacts.implementation_plan_id,
                    plan_hash=(stage_input.context.artifacts.implementation_plan_hash),
                    target_branch=stage_input.target_branch,
                    artifact_id=art_id,
                    artifact_version=art_ver,
                    evidence_digest=ev_digest,
                )

                actor = await _resolve_actor(
                    getattr(self.service, "identity_provider", None),
                    actor_id="operator",
                    default_role=ApprovalRole.REQUESTER,
                    display_name="Operator",
                    repository_id=stage_input.context.repository_id,
                )

                appr_req = self.service.create_approval_request(
                    actor=actor,
                    repository_id=stage_input.context.repository_id,
                    release_candidate_id=f"rc-{stage_input.workflow_id[:8]}",
                    artifact_binding=binding,
                    issue_id=stage_input.context.artifacts.issue_analysis_id,
                )
                approval_id = appr_req.approval_id
                stage_input.context.artifacts.approval_id = approval_id
                stage_input.context.artifacts.approval_hash = (
                    appr_req.artifact_binding.patch_hash
                )

            # Query current approval status
            appr = self.service.get_approval_request(approval_id)
            if not appr:
                return StageOutput(
                    stage_type=StageType.HUMAN_APPROVAL,
                    status=StageStatus.FAILED,
                    error=f"Approval request '{approval_id}' not found.",
                )

            summary = {
                "approval_id": appr.approval_id,
                "status": appr.status.value,
                "risk_level": appr.risk_level.value,
                "approvals_count": len(appr.decisions),
            }
            stage_input.context.record_stage_output(StageType.HUMAN_APPROVAL, summary)

            if appr.status == ApprovalStatus.PENDING:
                return StageOutput(
                    stage_type=StageType.HUMAN_APPROVAL,
                    status=StageStatus.WAITING,
                    produced_artifact_ids=[appr.approval_id],
                    summary=summary,
                    should_pause_for_human=True,
                )

            if appr.status == ApprovalStatus.APPROVED:
                return StageOutput(
                    stage_type=StageType.HUMAN_APPROVAL,
                    status=StageStatus.COMPLETED,
                    produced_artifact_ids=[appr.approval_id],
                    summary=summary,
                    should_pause_for_human=False,
                )

            return StageOutput(
                stage_type=StageType.HUMAN_APPROVAL,
                status=StageStatus.FAILED,
                produced_artifact_ids=[appr.approval_id],
                summary=summary,
                error=(
                    f"Approval request {approval_id} is in non-approved "
                    f"status: {appr.status.value}"
                ),
            )
        except Exception as exc:
            logger.exception("Human approval stage failed: %s", exc)
            return StageOutput(
                stage_type=StageType.HUMAN_APPROVAL,
                status=StageStatus.FAILED,
                error=f"Human approval stage failed: {exc}",
            )


class ControlledReleaseAdapter(WorkflowStageAdapter):
    """Adapter invoking Sprint 8 Controlled Release provider (Zero Auto-Merge)."""

    def __init__(self, service: ApprovalService | None = None) -> None:
        self.service = service or ApprovalService()

    async def execute(self, stage_input: StageInput) -> StageOutput:
        """Validate 13-point readiness criteria and create release PR."""
        try:
            approval_id = stage_input.context.artifacts.approval_id
            if not approval_id:
                return StageOutput(
                    stage_type=StageType.CONTROLLED_RELEASE,
                    status=StageStatus.FAILED,
                    error="Cannot execute release: missing approved request ID.",
                )

            # 1. Evaluate release readiness
            active_patch = _resolve_active_patch(
                stage_input.context,
                artifact_vault=getattr(self.service, "artifact_vault", None),
            )
            repo_path_to_check = (
                stage_input.repository_path
                if stage_input.repository_path
                and Path(stage_input.repository_path).is_dir()
                else None
            )
            plan_obj = stage_input.context.shared_data.get("implementation_plan")
            gen_obj = stage_input.context.shared_data.get("generation_result")
            ver_obj = stage_input.context.shared_data.get("verification_report")
            rev_obj = stage_input.context.shared_data.get("review_report")
            rep_session = stage_input.context.shared_data.get("repair_result")
            rep_ev = stage_input.context.shared_data.get("repair_evidence") or (
                _build_repair_evidence(rep_session) if rep_session is not None else None
            )
            readiness = self.service.evaluate_readiness(
                approval_id,
                repository_path=repo_path_to_check,
                plan=plan_obj,
                generation_result=gen_obj,
                verification_report=ver_obj,
                review_report=rev_obj,
                repair_session=rep_session,
                current_patch_hash=stage_input.context.get_effective_patch_hash(),
                current_review_hash=stage_input.context.artifacts.review_hash,
                patch_content=active_patch or None,
                repair_result=rep_ev,
            )
            if not readiness.is_release_ready:
                return StageOutput(
                    stage_type=StageType.CONTROLLED_RELEASE,
                    status=StageStatus.FAILED,
                    error=(
                        f"Release readiness checks failed: {readiness.blocking_reasons}"
                    ),
                )

            # 2. Execute release operation (Zero auto-merge: creates branch and PR)
            actor = await _resolve_actor(
                getattr(self.service, "identity_provider", None),
                actor_id="release_operator",
                default_role=ApprovalRole.RELEASE_OPERATOR,
                display_name="Release Operator",
                repository_id=stage_input.context.repository_id,
            )

            rec = await self.service.execute_release(
                actor=actor,
                approval_id=approval_id,
                dry_run=stage_input.configuration.dry_run,
                patch_content=active_patch or None,
                commit_message=(
                    f"Release candidate for issue {stage_input.issue_reference}"
                ),
                repository_path=repo_path_to_check,
                plan=plan_obj,
                generation_result=gen_obj,
                verification_report=ver_obj,
                review_report=rev_obj,
                repair_session=rep_session,
                repair_result=rep_ev,
            )

            stage_input.context.artifacts.release_id = rec.release_id
            if rec.pull_request:
                stage_input.context.artifacts.release_pr_number = (
                    rec.pull_request.pr_number
                )
                stage_input.context.artifacts.release_pr_url = rec.pull_request.pr_url

            summary = {
                "release_id": rec.release_id,
                "status": rec.status.value,
                "pr_number": (rec.pull_request.pr_number if rec.pull_request else None),
                "pr_url": (rec.pull_request.pr_url if rec.pull_request else None),
                "source_branch": (
                    rec.pull_request.source_branch if rec.pull_request else None
                ),
                "dry_run": stage_input.configuration.dry_run,
            }
            stage_input.context.record_stage_output(
                StageType.CONTROLLED_RELEASE, summary
            )

            return StageOutput(
                stage_type=StageType.CONTROLLED_RELEASE,
                status=StageStatus.COMPLETED,
                produced_artifact_ids=[rec.release_id],
                summary=summary,
            )
        except Exception as exc:
            logger.exception("Controlled release stage failed: %s", exc)
            return StageOutput(
                stage_type=StageType.CONTROLLED_RELEASE,
                status=StageStatus.FAILED,
                error=f"Controlled release stage failed: {exc}",
            )
