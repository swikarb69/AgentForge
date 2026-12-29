"""Regression and integration tests for Phase 5.14.2 recovery & consistency.

Verifies:
1. Typed WorkflowContext serialization/hydration across all 7 domain models.
2. Legacy un-enveloped shared_data dictionary compatibility.
3. Closed-allowlist fail-closed rejection of unknown/malformed envelopes.
4. Per-stage durable SQLite checkpointing during live execution & mid-run crash.
5. Real adapter recovery across restart from generation through approval.
6. Post-restart automatic repair using persisted typed VerificationReport.
7. Multi-worker SQLite ApprovalService authoritative reads over RAM cache.
8. Multi-worker optimistic concurrency detection on concurrent updates.
9. Shared ApprovalService singleton wiring between StageRegistry and API routes.
10. Fail-closed verify_artifact_integrity on missing disk/vault artifacts.
11. Atomic PatchBuilder.save_artifact preserving existing artifact on failure.
12. Atomic repair patch write helper preserving existing file & exact bytes.
13. Startup reconciliation of QUEUED, CANCELLING, and safe RUNNING workflows.
14. Startup reconciliation failing CONTROLLED_RELEASE and skipping active locks.
15. FastAPI lifespan startup invoking startup reconciliation cleanly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.api.routes import approval as approval_routes
from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.exceptions import ApprovalPolicyViolationError
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import (
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.integrity import compute_patch_sha256
from backend.app.approval.models import (
    ApprovalPolicy,
    ApprovalRole,
    ApprovalStatus,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.service import ApprovalService
from backend.app.debugging.models import (
    RepairEvaluationVerdict,
    RepairResult,
    RepairState,
)
from backend.app.debugging.service import DebuggingService
from backend.app.execution.models import VerificationReport
from backend.app.execution.service import ExecutionService
from backend.app.generation.models import (
    GenerationResult,
    GenerationStatus,
    PatchValidation,
)
from backend.app.generation.patch import PatchBuilder
from backend.app.generation.provider import get_provider
from backend.app.generation.service import GenerationService
from backend.app.issue.models import Issue, IssueAnalysis, IssueContext
from backend.app.main import app
from backend.app.orchestration import service as orchestration_service_module
from backend.app.orchestration.adapters import (
    AutomaticRepairAdapter,
    CodeGenerationAdapter,
    CodeReviewAdapter,
    ControlledReleaseAdapter,
    HumanApprovalAdapter,
    ImplementationPlanningAdapter,
    IssueAnalysisAdapter,
    RepositoryAnalysisAdapter,
    _write_patch_atomically,
)
from backend.app.orchestration.context import (
    WorkflowArtifactReferences,
    WorkflowContext,
)
from backend.app.orchestration.exceptions import WorkflowArtifactIntegrityError
from backend.app.orchestration.executor import WorkflowExecutor
from backend.app.orchestration.models import WorkflowRun, WorkflowStage
from backend.app.orchestration.recovery import (
    WorkflowRecoveryManager,
    verify_artifact_integrity,
)
from backend.app.orchestration.service import (
    OrchestrationService,
    get_orchestration_service,
)
from backend.app.orchestration.stage_registry import StageRegistry
from backend.app.orchestration.stages import (
    StageDefinition,
    StageInput,
    StageOutput,
    WorkflowStageAdapter,
)
from backend.app.orchestration.states import (
    StageStatus,
    StageType,
    WorkflowStatus,
)
from backend.app.orchestration.storage import (
    FileWorkflowStore,
    SqliteWorkflowStore,
)
from backend.app.planning.models import (
    ImplementationPlan,
    PlanStatus,
    PlanValidation,
)
from backend.app.repository.models import RepositoryInfo
from backend.app.review.models import ReviewReport


def _sample_models(repo_dir: Path) -> dict[str, Any]:
    """Construct valid instances of all 7 typed models in shared_data."""
    repo_info = RepositoryInfo(
        repository_name=repo_dir.name,
        root_path=str(repo_dir),
        total_files=2,
        total_source_files=1,
        total_test_files=1,
        language_counts={"python": 2},
    )
    issue_ctx = IssueContext(
        analysis=IssueAnalysis(
            issue=Issue(
                id="ISS-1",
                title="Fix bug",
                description="Fix return value",
            ),
            requirements=[],
            acceptance_criteria=[],
            constraints=[],
            keywords=["fix"],
            references=[],
            endpoints=[],
        ),
        relevant_files=["app.py"],
        relevant_symbols=[],
        relevant_chunks=[],
        matches=[],
    )
    plan = ImplementationPlan(
        id="PLAN-1",
        issue_id="ISS-1",
        objective="Fix bug",
        summary="Update app.py",
        status=PlanStatus.READY,
        validation=PlanValidation(valid=True, status=PlanStatus.READY),
    )
    patch_text = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"
    )
    gen_res = GenerationResult(
        generation_id="gen-1",
        status=GenerationStatus.VALIDATED,
        changes=[],
        validation=PatchValidation(valid=True, status=GenerationStatus.VALIDATED),
        patch_content=patch_text,
        provider_type="mock",
    )
    ver_report = VerificationReport(
        execution_id="exec-1",
        execution_success=True,
        patch_applied=True,
        tests_executed=True,
        verification_passed=True,
    )
    rep_res = RepairResult(
        repair_id="rep-1",
        repository_path=str(repo_dir),
        initial_execution_id="exec-1",
        current_state=RepairState.SUCCEEDED,
        final_verdict=RepairEvaluationVerdict.FIXED,
        final_patch="diff --git a/app.py b/app.py\n",
    )
    rev_report = ReviewReport(
        review_id="rev-1",
        repository_path=str(repo_dir),
    )
    return {
        "repository_info": repo_info,
        "issue_context": issue_ctx,
        "implementation_plan": plan,
        "generation_result": gen_res,
        "verification_report": ver_report,
        "repair_result": rep_res,
        "review_report": rev_report,
        "active_patch": gen_res.patch_content,
        "patch_path": str(repo_dir / "gen-1.patch"),
    }


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n"
        "def test_add() -> None:\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    return repo


# ============================================================================
# 1-3. Typed WorkflowContext Serialization & Hydration
# ============================================================================


@pytest.mark.anyio
async def test_typed_workflow_context_roundtrip_all_7_models(
    tmp_path: Path,
) -> None:
    """All 7 Pydantic models serialize with envelopes and hydrate cleanly."""
    repo = _make_sample_repo(tmp_path)
    shared = _sample_models(repo)
    run = WorkflowRun(
        workflow_id="wf-typed-7",
        status=WorkflowStatus.RUNNING,
        requested_by="dev",
        repository_reference=str(repo),
        issue_reference="Fix bug",
    )
    ctx = WorkflowContext(
        workflow_id="wf-typed-7",
        repository_id=str(repo),
        repository_path=repo,
        issue_reference="Fix bug",
        shared_data=shared,
    )

    raw = json.loads(ctx.model_dump_json())
    repo_env = raw["shared_data"]["repository_info"]
    plan_env = raw["shared_data"]["implementation_plan"]
    rev_env = raw["shared_data"]["review_report"]
    assert repo_env["__af_type__"] == "RepositoryInfo"
    assert repo_env["__af_schema__"] == 1
    assert plan_env["__af_type__"] == "ImplementationPlan"
    assert rev_env["__af_type__"] == "ReviewReport"

    db_path = tmp_path / "wf.db"
    s1 = SqliteWorkflowStore(db_path=db_path)
    await s1.save(run, ctx)
    s1.close()

    s2 = SqliteWorkflowStore(db_path=db_path)
    try:
        loaded = await s2.get("wf-typed-7")
        assert loaded is not None
        _, rec_ctx = loaded
    finally:
        s2.close()

    assert isinstance(rec_ctx.shared_data["repository_info"], RepositoryInfo)
    assert isinstance(rec_ctx.shared_data["issue_context"], IssueContext)
    assert isinstance(rec_ctx.shared_data["implementation_plan"], ImplementationPlan)
    assert isinstance(rec_ctx.shared_data["generation_result"], GenerationResult)
    assert isinstance(rec_ctx.shared_data["verification_report"], VerificationReport)
    assert isinstance(rec_ctx.shared_data["repair_result"], RepairResult)
    assert isinstance(rec_ctx.shared_data["review_report"], ReviewReport)
    assert rec_ctx.shared_data["active_patch"] == shared["active_patch"]

    fs = FileWorkflowStore(directory=tmp_path / "file_wf")
    await fs.save(run, ctx)
    loaded_fs = await fs.get("wf-typed-7")
    assert loaded_fs is not None
    assert isinstance(
        loaded_fs[1].shared_data["implementation_plan"], ImplementationPlan
    )


def test_typed_workflow_context_legacy_unenveloped_fallback(
    tmp_path: Path,
) -> None:
    """Legacy plain dicts under known keys hydrate into typed models."""
    repo = _make_sample_repo(tmp_path)
    models = _sample_models(repo)
    legacy_shared = {
        k: (v.model_dump(mode="json") if hasattr(v, "model_dump") else v)
        for k, v in models.items()
    }
    ctx = WorkflowContext.model_validate(
        {
            "workflow_id": "wf-legacy",
            "repository_id": str(repo),
            "issue_reference": "Fix bug",
            "shared_data": legacy_shared,
        }
    )
    assert isinstance(ctx.shared_data["repository_info"], RepositoryInfo)
    assert isinstance(ctx.shared_data["issue_context"], IssueContext)
    assert isinstance(ctx.shared_data["implementation_plan"], ImplementationPlan)
    assert isinstance(ctx.shared_data["generation_result"], GenerationResult)
    assert isinstance(ctx.shared_data["verification_report"], VerificationReport)
    assert isinstance(ctx.shared_data["repair_result"], RepairResult)
    assert isinstance(ctx.shared_data["review_report"], ReviewReport)


def test_typed_workflow_context_rejects_unknown_and_malformed_envelopes() -> None:
    """Allowlist rejects unknown __af_type__, bad schema, or extra keys."""
    with pytest.raises(ValidationError, match="Unsupported or unknown __af_type__"):
        WorkflowContext.model_validate(
            {
                "workflow_id": "wf-bad-type",
                "repository_id": "r",
                "issue_reference": "i",
                "shared_data": {
                    "evil": {
                        "__af_type__": "subprocess.Popen",
                        "__af_schema__": 1,
                        "data": {},
                    }
                },
            }
        )

    with pytest.raises(ValidationError, match="Unsupported __af_schema__"):
        WorkflowContext.model_validate(
            {
                "workflow_id": "wf-bad-ver",
                "repository_id": "r",
                "issue_reference": "i",
                "shared_data": {
                    "implementation_plan": {
                        "__af_type__": "ImplementationPlan",
                        "__af_schema__": 99,
                        "data": {"objective": "x", "summary": "y"},
                    }
                },
            }
        )

    with pytest.raises(ValidationError, match="Unexpected envelope keys"):
        WorkflowContext.model_validate(
            {
                "workflow_id": "wf-extra",
                "repository_id": "r",
                "issue_reference": "i",
                "shared_data": {
                    "implementation_plan": {
                        "__af_type__": "ImplementationPlan",
                        "__af_schema__": 1,
                        "data": {"objective": "x", "summary": "y"},
                        "__class__": "os.system",
                    }
                },
            }
        )

    with pytest.raises(ValidationError, match="Malformed typed envelope payload"):
        WorkflowContext.model_validate(
            {
                "workflow_id": "wf-bad-payload",
                "repository_id": "r",
                "issue_reference": "i",
                "shared_data": {
                    "implementation_plan": {
                        "__af_type__": "ImplementationPlan",
                        "__af_schema__": 1,
                        "data": ["not-a-dict"],
                    }
                },
            }
        )


# ============================================================================
# 4-6. Durable Checkpointing & Real-Adapter Crash Recovery
# ============================================================================


class _CrashError(BaseException):
    """Simulated abrupt worker termination (bypasses except Exception)."""


class _CheckpointedCrashAdapter(WorkflowStageAdapter):
    """Verifies earlier stages + RUNNING state persisted before crashing."""

    def __init__(self, store: SqliteWorkflowStore) -> None:
        self.store = store
        self.saw_durable_checkpoint = False

    async def execute(self, stage_input: StageInput) -> StageOutput:
        persisted = await self.store.get_run(stage_input.workflow_id)
        if persisted is not None:
            plan_stage = persisted.stages[StageType.IMPLEMENTATION_PLANNING]
            self.saw_durable_checkpoint = (
                StageType.REPOSITORY_ANALYSIS in persisted.completed_stages
                and StageType.ISSUE_ANALYSIS in persisted.completed_stages
                and plan_stage.status == StageStatus.RUNNING
            )
        raise _CrashError("Simulated SIGKILL during stage 3")


class _PassStageAdapter(WorkflowStageAdapter):
    def __init__(
        self, stype: StageType, key: str | None = None, model: Any = None
    ) -> None:
        self.stype = stype
        self.key = key
        self.model = model

    async def execute(self, stage_input: StageInput) -> StageOutput:
        if self.key and self.model is not None:
            stage_input.context.shared_data[self.key] = self.model
        if self.stype == StageType.REPOSITORY_ANALYSIS:
            stage_input.context.artifacts.repository_analysis_id = "rep-info-1"
        elif self.stype == StageType.ISSUE_ANALYSIS:
            stage_input.context.artifacts.issue_analysis_id = "iss-1"
        elif self.stype == StageType.IMPLEMENTATION_PLANNING:
            stage_input.context.artifacts.implementation_plan_id = "plan-1"
        return StageOutput(
            stage_type=self.stype,
            status=StageStatus.COMPLETED,
            produced_artifact_ids=[f"art-{self.stype.value}"],
        )


@pytest.mark.anyio
async def test_per_stage_checkpointing_persists_progress_and_midrun_crash(
    tmp_path: Path,
) -> None:
    """Executor checkpoints transitions so crashes never lose prior stages."""
    repo = _make_sample_repo(tmp_path)
    models = _sample_models(repo)
    db_path = tmp_path / "checkpoint.db"
    store1 = SqliteWorkflowStore(db_path=db_path)

    registry = StageRegistry()
    registry.register(
        StageDefinition(
            stage_type=StageType.REPOSITORY_ANALYSIS,
            name="Repo",
            description="Repo",
        ),
        _PassStageAdapter(
            StageType.REPOSITORY_ANALYSIS,
            "repository_info",
            models["repository_info"],
        ),
    )
    registry.register(
        StageDefinition(
            stage_type=StageType.ISSUE_ANALYSIS,
            name="Issue",
            description="Issue",
            prerequisites=[StageType.REPOSITORY_ANALYSIS],
        ),
        _PassStageAdapter(
            StageType.ISSUE_ANALYSIS,
            "issue_context",
            models["issue_context"],
        ),
    )
    crash_adapter = _CheckpointedCrashAdapter(store1)
    registry.register(
        StageDefinition(
            stage_type=StageType.IMPLEMENTATION_PLANNING,
            name="Plan",
            description="Plan",
            prerequisites=[StageType.ISSUE_ANALYSIS],
        ),
        crash_adapter,
    )

    executor = WorkflowExecutor(stage_registry=registry, store=store1)
    run = WorkflowRun(
        workflow_id="wf-midcrash",
        status=WorkflowStatus.CREATED,
        requested_by="dev",
        repository_reference=str(repo),
        issue_reference="Fix bug",
    )
    ctx = WorkflowContext(
        workflow_id="wf-midcrash",
        repository_id=str(repo),
        repository_path=repo,
        issue_reference="Fix bug",
    )
    await store1.save(run, ctx)

    with pytest.raises(_CrashError):
        await executor.execute(run, ctx)
    assert crash_adapter.saw_durable_checkpoint is True
    store1.close()

    store2 = SqliteWorkflowStore(db_path=db_path)
    try:
        loaded = await store2.get("wf-midcrash")
        assert loaded is not None
        r2, c2 = loaded
        assert r2.status == WorkflowStatus.RUNNING
        assert StageType.REPOSITORY_ANALYSIS in r2.completed_stages
        assert StageType.ISSUE_ANALYSIS in r2.completed_stages
        plan_stage = r2.stages[StageType.IMPLEMENTATION_PLANNING]
        assert plan_stage.status == StageStatus.RUNNING
        assert isinstance(c2.shared_data["repository_info"], RepositoryInfo)
        assert isinstance(c2.shared_data["issue_context"], IssueContext)
    finally:
        store2.close()


class _StubPassVerificationAdapter(WorkflowStageAdapter):
    async def execute(self, stage_input: StageInput) -> StageOutput:
        report = VerificationReport(
            execution_id="exec-pass-1",
            execution_success=True,
            patch_applied=True,
            tests_executed=True,
            verification_passed=True,
        )
        stage_input.context.artifacts.execution_id = report.execution_id
        stage_input.context.shared_data["verification_report"] = report
        return StageOutput(
            stage_type=StageType.EXECUTION_VERIFICATION,
            status=StageStatus.COMPLETED,
            produced_artifact_ids=[report.execution_id],
        )


@pytest.mark.anyio
async def test_real_adapter_recovery_resume_generation_to_approval_across_restart(
    tmp_path: Path,
) -> None:
    """Real adapters recover across restart cleanly through HumanApproval."""
    repo = _make_sample_repo(tmp_path)
    wf_db = tmp_path / "orch_real.db"
    gov_db = tmp_path / "gov_real.db"
    vault_db = tmp_path / "vault_real.db"

    def _build_registry(approval_svc: ApprovalService) -> StageRegistry:
        reg = StageRegistry()
        reg.register(
            StageDefinition(
                stage_type=StageType.REPOSITORY_ANALYSIS,
                name="Repo",
                description="Repo",
            ),
            RepositoryAnalysisAdapter(),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.ISSUE_ANALYSIS,
                name="Issue",
                description="Issue",
                prerequisites=[StageType.REPOSITORY_ANALYSIS],
            ),
            IssueAnalysisAdapter(),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.IMPLEMENTATION_PLANNING,
                name="Plan",
                description="Plan",
                prerequisites=[StageType.ISSUE_ANALYSIS],
            ),
            ImplementationPlanningAdapter(),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.CODE_GENERATION,
                name="Gen",
                description="Gen",
                prerequisites=[StageType.IMPLEMENTATION_PLANNING],
            ),
            CodeGenerationAdapter(
                service=GenerationService(
                    provider=get_provider("mock"),
                    patch_builder=PatchBuilder(artifact_dir=str(tmp_path / "patches")),
                ),
                artifact_vault=approval_svc.artifact_vault,
            ),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.EXECUTION_VERIFICATION,
                name="Exec",
                description="Exec",
                prerequisites=[StageType.CODE_GENERATION],
            ),
            _StubPassVerificationAdapter(),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.AUTOMATIC_REPAIR,
                name="Repair",
                description="Repair",
                required=False,
                prerequisites=[StageType.EXECUTION_VERIFICATION],
            ),
            AutomaticRepairAdapter(artifact_vault=approval_svc.artifact_vault),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.CODE_REVIEW,
                name="Review",
                description="Review",
                prerequisites=[StageType.EXECUTION_VERIFICATION],
            ),
            CodeReviewAdapter(),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.HUMAN_APPROVAL,
                name="Approval",
                description="Approval",
                prerequisites=[StageType.CODE_REVIEW],
            ),
            HumanApprovalAdapter(service=approval_svc),
        )
        reg.register(
            StageDefinition(
                stage_type=StageType.CONTROLLED_RELEASE,
                name="Release",
                description="Release",
                prerequisites=[StageType.HUMAN_APPROVAL],
            ),
            ControlledReleaseAdapter(service=approval_svc),
        )
        return reg

    vault1 = SqliteArtifactVault(db_path=vault_db)
    gov1 = SqliteGovernanceStore(db_path=gov_db, vault=vault1)
    appr1 = ApprovalService(artifact_vault=vault1, governance_store=gov1)
    store1 = SqliteWorkflowStore(db_path=wf_db)
    reg1 = _build_registry(appr1)

    issue_desc = "Update src/app.py function add to return a + b"
    run = WorkflowRun(
        workflow_id="wf-real-recover",
        status=WorkflowStatus.CREATED,
        requested_by="dev",
        repository_reference=str(repo),
        issue_reference=issue_desc,
    )
    ctx = WorkflowContext(
        workflow_id="wf-real-recover",
        repository_id=str(repo),
        repository_path=repo,
        issue_reference=issue_desc,
    )
    await store1.save(run, ctx)

    executor1 = WorkflowExecutor(stage_registry=reg1, store=store1)
    executor1.workflow_sm.transition(run, WorkflowStatus.QUEUED)
    executor1.workflow_sm.transition(run, WorkflowStatus.RUNNING)
    await store1.save(run, ctx)

    for stype in (
        StageType.REPOSITORY_ANALYSIS,
        StageType.ISSUE_ANALYSIS,
        StageType.IMPLEMENTATION_PLANNING,
        StageType.CODE_GENERATION,
        StageType.EXECUTION_VERIFICATION,
    ):
        st = run.get_or_create_stage(stype)
        _, adapter = reg1.get(stype)
        res = await adapter.execute(
            StageInput(
                workflow_id=run.workflow_id,
                stage=st,
                context=ctx,
                repository_path=repo,
                issue_reference=run.issue_reference,
                configuration=ctx.configuration,
            )
        )
        assert res.status == StageStatus.COMPLETED, f"{stype} failed: {res.error}"
        executor1.stage_sm.transition(st, StageStatus.RUNNING)
        executor1.stage_sm.transition(st, StageStatus.COMPLETED)
        run.add_completed_stage(stype)
        await store1.save(run, ctx)

    rev_stage = run.get_or_create_stage(StageType.CODE_REVIEW)
    executor1.stage_sm.transition(rev_stage, StageStatus.RUNNING)
    run.current_stage = StageType.CODE_REVIEW
    await store1.save(run, ctx)
    store1.close()

    # Restart cleanly with new store, approval service, and registry
    vault2 = SqliteArtifactVault(db_path=vault_db)
    gov2 = SqliteGovernanceStore(db_path=gov_db, vault=vault2)
    appr2 = ApprovalService(artifact_vault=vault2, governance_store=gov2)
    store2 = SqliteWorkflowStore(db_path=wf_db)
    try:
        reg2 = _build_registry(appr2)
        mgr = WorkflowRecoveryManager(store=store2, stage_registry=reg2)
        recovered = await mgr.recover("wf-real-recover")
        assert recovered.status == WorkflowStatus.WAITING_FOR_APPROVAL
        assert StageType.CODE_REVIEW in recovered.completed_stages
        rec_ctx = await store2.get_context("wf-real-recover")
        assert rec_ctx is not None
        assert rec_ctx.artifacts.approval_id is not None
        stored_req = appr2.get_approval_request(rec_ctx.artifacts.approval_id)
        assert stored_req.status == ApprovalStatus.PENDING
        assert (
            stored_req.artifact_binding.patch_hash
            == rec_ctx.artifacts.generation_patch_hash
        )
    finally:
        store2.close()


@pytest.mark.anyio
async def test_repair_recovery_across_restart_uses_persisted_report(
    tmp_path: Path,
) -> None:
    """AutomaticRepairAdapter uses typed VerificationReport after restart."""
    repo = _make_sample_repo(tmp_path)
    wf_db = tmp_path / "repair_wf.db"

    failed_report = VerificationReport(
        execution_id="exec-fail-restart",
        execution_success=False,
        patch_applied=True,
        tests_executed=True,
        verification_passed=False,
        failures=["AssertionError: 1 - 2 != 3"],
    )
    models = _sample_models(repo)
    run = WorkflowRun(
        workflow_id="wf-repair-restart",
        status=WorkflowStatus.RUNNING,
        requested_by="dev",
        repository_reference=str(repo),
        issue_reference="Fix add",
    )
    run.add_completed_stage(StageType.EXECUTION_VERIFICATION)
    ctx = WorkflowContext(
        workflow_id="wf-repair-restart",
        repository_id=str(repo),
        repository_path=repo,
        issue_reference="Fix add",
        artifacts=WorkflowArtifactReferences(
            execution_id=failed_report.execution_id,
            implementation_plan_id=models["implementation_plan"].id,
            generation_id="gen-1",
        ),
        shared_data={
            "verification_report": failed_report,
            "implementation_plan": models["implementation_plan"],
        },
    )

    s1 = SqliteWorkflowStore(db_path=wf_db)
    await s1.save(run, ctx)
    s1.close()

    s2 = SqliteWorkflowStore(db_path=wf_db)
    try:
        loaded = await s2.get("wf-repair-restart")
        assert loaded is not None
        _, hydrated_ctx = loaded
        fresh_exec_service = ExecutionService()
        assert fresh_exec_service.get_report("exec-fail-restart") is None

        debugging_svc = DebuggingService(execution_service=fresh_exec_service)
        repaired_patch = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n+++ b/app.py\n"
            "@@ -1 +1 @@\n-    return a - b\n+    return a + b\n"
        )
        expected_result = RepairResult(
            repair_id="rep-recovered",
            repository_path=str(repo),
            initial_execution_id="exec-fail-restart",
            current_state=RepairState.SUCCEEDED,
            final_verdict=RepairEvaluationVerdict.FIXED,
            final_patch=repaired_patch,
        )
        debugging_svc.controller.run_repair = AsyncMock(  # type: ignore[method-assign]
            return_value=expected_result
        )

        adapter = AutomaticRepairAdapter(service=debugging_svc)
        st = WorkflowStage(
            stage_type=StageType.AUTOMATIC_REPAIR,
            status=StageStatus.RUNNING,
            order=6,
        )
        out = await adapter.execute(
            StageInput(
                workflow_id="wf-repair-restart",
                stage=st,
                context=hydrated_ctx,
                repository_path=repo,
                issue_reference="Fix add",
                configuration=hydrated_ctx.configuration,
            )
        )
        assert out.status == StageStatus.COMPLETED
        debugging_svc.controller.run_repair.assert_awaited_once()
        run_kwargs = debugging_svc.controller.run_repair.call_args.kwargs
        passed_report = run_kwargs["initial_report"]
        assert isinstance(passed_report, VerificationReport)
        assert passed_report.execution_id == "exec-fail-restart"
    finally:
        s2.close()


# ============================================================================
# 7-9. Multi-Worker Approval Coherence, Concurrency & Shared Singleton
# ============================================================================


def test_multi_worker_sqlite_approval_read_visibility(tmp_path: Path) -> None:
    """Worker B sees Worker A's SQLite approval transition over RAM cache."""
    db_file = tmp_path / "gov_workers.db"
    vault_file = tmp_path / "vault_workers.db"

    def _new_worker() -> ApprovalService:
        vault = SqliteArtifactVault(db_path=vault_file)
        gov = SqliteGovernanceStore(db_path=db_file, vault=vault)
        return ApprovalService(artifact_vault=vault, governance_store=gov)

    worker_a = _new_worker()
    worker_b = _new_worker()

    patch = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a=1\n+a=2\n"
    )
    patch_hash = compute_patch_sha256(patch)
    binding = ArtifactBinding(patch_hash=patch_hash, target_branch="main")

    requester = UserIdentity(
        actor_id="req-user",
        username="req-user",
        display_name="Requester",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"owner/repo": [RepositoryPermission.WRITE]},
        is_verified=True,
    )
    approver = UserIdentity(
        actor_id="appr-user",
        username="appr-user",
        display_name="Approver",
        roles=[ApprovalRole.APPROVER],
        repository_permissions={"owner/repo": [RepositoryPermission.APPROVE]},
        is_verified=True,
    )

    created = worker_a.create_approval_request(
        actor=requester,
        repository_id="owner/repo",
        release_candidate_id="rc-1",
        artifact_binding=binding,
    )

    cached_b = worker_b.get_approval_request(created.approval_id, actor=approver)
    assert cached_b.status == ApprovalStatus.PENDING

    worker_a.submit_decision(
        actor=approver,
        approval_id=created.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="LGTM",
        current_patch_hash=patch_hash,
    )

    fresh_b = worker_b.get_approval_request(created.approval_id, actor=approver)
    assert fresh_b.status == ApprovalStatus.APPROVED
    listed_b = worker_b.list_approval_requests(
        actor=approver, repository_id="owner/repo"
    )
    assert len(listed_b) == 1
    assert listed_b[0].status == ApprovalStatus.APPROVED


def test_multi_worker_approval_optimistic_concurrency_conflict(
    tmp_path: Path,
) -> None:
    """Concurrent update using stale updated_at fails cleanly."""
    db_file = tmp_path / "gov_conflict.db"
    vault_file = tmp_path / "vault_conflict.db"

    def _new_worker() -> ApprovalService:
        vault = SqliteArtifactVault(db_path=vault_file)
        gov = SqliteGovernanceStore(db_path=db_file, vault=vault)
        return ApprovalService(artifact_vault=vault, governance_store=gov)

    w1 = _new_worker()
    w2 = _new_worker()

    patch_hash = "d" * 64
    req_actor = UserIdentity(
        actor_id="req-1",
        username="req-1",
        display_name="Requester",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"owner/repo": [RepositoryPermission.WRITE]},
        is_verified=True,
    )
    approver_1 = UserIdentity(
        actor_id="appr-1",
        username="appr-1",
        display_name="Approver 1",
        roles=[ApprovalRole.APPROVER],
        repository_permissions={"owner/repo": [RepositoryPermission.APPROVE]},
        is_verified=True,
    )

    created = w1.create_approval_request(
        actor=req_actor,
        repository_id="owner/repo",
        release_candidate_id="rc-2",
        artifact_binding=ArtifactBinding(patch_hash=patch_hash, target_branch="main"),
        policy=ApprovalPolicy(min_approvals=2),
    )

    snap_w1 = w1.request_service.get_request(created.approval_id)
    snap_w2 = w2.request_service.get_request(created.approval_id)
    prev_ts_w2 = snap_w2.updated_at

    updated_w1 = w1.decision_service.submit_decision(
        actor=approver_1,
        approval_id=created.approval_id,
        outcome=DecisionOutcome.APPROVED,
        associated_patch_hash=patch_hash,
    )
    assert len(updated_w1.decisions) == 1
    assert snap_w1.approval_id == created.approval_id

    with pytest.raises(
        ApprovalPolicyViolationError, match="Concurrent update conflict"
    ):
        w2.request_service.persist_request(snap_w2, expected_updated_at=prev_ts_w2)


def test_shared_approval_service_singleton_wiring() -> None:
    """get_orchestration_service wires shared API ApprovalService singleton."""
    old_global = orchestration_service_module._global_service
    orchestration_service_module._global_service = None
    try:
        svc = get_orchestration_service()
        _, human_adapter = svc.stage_registry.get(StageType.HUMAN_APPROVAL)
        _, release_adapter = svc.stage_registry.get(StageType.CONTROLLED_RELEASE)
        assert isinstance(human_adapter, HumanApprovalAdapter)
        assert isinstance(release_adapter, ControlledReleaseAdapter)
        assert human_adapter.service is approval_routes.approval_service
        assert release_adapter.service is approval_routes.approval_service
    finally:
        orchestration_service_module._global_service = old_global


# ============================================================================
# 10-12. Fail-Closed Artifact Integrity & Atomic Patch Writes
# ============================================================================


def test_verify_artifact_integrity_fails_closed_missing_disk_or_vault(
    tmp_path: Path,
) -> None:
    """Missing disk patch_path or missing vault artifact must fail closed."""
    patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-1\n+2\n"
    patch_hash = compute_patch_sha256(patch)
    run = WorkflowRun(
        workflow_id="wf-missing-art",
        status=WorkflowStatus.PAUSED,
        requested_by="dev",
        repository_reference="owner/repo",
        issue_reference="issue",
    )
    run.completed_stages = [StageType.CODE_GENERATION]

    missing_path = tmp_path / "does_not_exist.patch"
    ctx_missing_disk = WorkflowContext(
        workflow_id="wf-missing-art",
        repository_id="owner/repo",
        issue_reference="issue",
        artifacts=WorkflowArtifactReferences(
            generation_id="gen-1",
            generation_patch_hash=patch_hash,
        ),
        shared_data={"patch_path": str(missing_path)},
    )
    with pytest.raises(WorkflowArtifactIntegrityError, match="Missing patch artifact"):
        verify_artifact_integrity(run, ctx_missing_disk)

    vault = SqliteArtifactVault(db_path=tmp_path / "vault_missing.db")
    ctx_missing_vault = WorkflowContext(
        workflow_id="wf-missing-art",
        repository_id="owner/repo",
        issue_reference="issue",
        artifacts=WorkflowArtifactReferences(
            generation_id="gen-1",
            generation_patch_hash=patch_hash,
            active_artifact_id="art-nonexistent",
        ),
    )
    with pytest.raises(
        WorkflowArtifactIntegrityError, match="Missing or corrupted vault"
    ):
        verify_artifact_integrity(run, ctx_missing_vault, artifact_vault=vault)


def test_patch_builder_atomic_write_preserves_existing_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PatchBuilder writes exact UTF-8 bytes atomically without corrupting."""
    builder = PatchBuilder(artifact_dir=str(tmp_path))
    original = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-1\n+2\n"
    target = builder.save_artifact("gen-atomic", original)
    assert target.read_bytes() == original.encode("utf-8")

    def _boom(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("Simulated disk rename failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="Simulated disk rename failure"):
        builder.save_artifact("gen-atomic", "CORRUPTED PARTIAL")

    assert target.read_bytes() == original.encode("utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["gen-atomic.patch"]


def test_automatic_repair_atomic_patch_write_and_exact_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_write_patch_atomically preserves existing file on replace error."""
    patch_file = tmp_path / "repair" / "rep-1.patch"
    initial = "diff --git a/b.py b/b.py\n-old\n+new\n"
    _write_patch_atomically(patch_file, initial)
    assert patch_file.read_bytes() == initial.encode("utf-8")

    def _fail_replace(*_args: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        _write_patch_atomically(patch_file, "broken")

    assert patch_file.read_bytes() == initial.encode("utf-8")
    assert [p.name for p in patch_file.parent.iterdir()] == ["rep-1.patch"]


# ============================================================================
# 13-15. Startup Reconciliation & FastAPI Lifespan Integration
# ============================================================================


@pytest.mark.anyio
async def test_startup_reconciliation_queued_cancelling_safe_running(
    tmp_path: Path,
) -> None:
    """Reconcile QUEUED->PAUSED, CANCELLING->CANCELLED, safe RUNNING->PAUSED."""
    db_path = tmp_path / "reconcile_safe.db"
    store = SqliteWorkflowStore(db_path=db_path)

    try:
        r_queued = WorkflowRun(
            workflow_id="wf-q",
            status=WorkflowStatus.QUEUED,
            requested_by="dev",
            repository_reference="repo",
            issue_reference="iss",
        )
        await store.save(
            r_queued,
            WorkflowContext(
                workflow_id="wf-q",
                repository_id="repo",
                issue_reference="iss",
            ),
        )

        r_canc = WorkflowRun(
            workflow_id="wf-c",
            status=WorkflowStatus.CANCELLING,
            requested_by="dev",
            repository_reference="repo",
            issue_reference="iss",
            cancellation_reason="User stopped",
        )
        r_canc.stages[StageType.ISSUE_ANALYSIS] = WorkflowStage(
            stage_type=StageType.ISSUE_ANALYSIS,
            status=StageStatus.RUNNING,
            order=2,
        )
        await store.save(
            r_canc,
            WorkflowContext(
                workflow_id="wf-c",
                repository_id="repo",
                issue_reference="iss",
            ),
        )

        r_run = WorkflowRun(
            workflow_id="wf-r",
            status=WorkflowStatus.RUNNING,
            requested_by="dev",
            repository_reference="repo",
            issue_reference="iss",
            current_stage=StageType.ISSUE_ANALYSIS,
        )
        r_run.completed_stages = [StageType.REPOSITORY_ANALYSIS]
        r_run.stages[StageType.REPOSITORY_ANALYSIS] = WorkflowStage(
            stage_type=StageType.REPOSITORY_ANALYSIS,
            status=StageStatus.COMPLETED,
            order=1,
        )
        r_run.stages[StageType.ISSUE_ANALYSIS] = WorkflowStage(
            stage_type=StageType.ISSUE_ANALYSIS,
            status=StageStatus.RUNNING,
            order=2,
        )
        await store.save(
            r_run,
            WorkflowContext(
                workflow_id="wf-r",
                repository_id="repo",
                issue_reference="iss",
                artifacts=WorkflowArtifactReferences(repository_analysis_id="ra-1"),
            ),
        )

        mgr = WorkflowRecoveryManager(store=store)
        actions = await mgr.reconcile_interrupted_workflows()
        assert len(actions) == 3

        queued_after = await store.get_run("wf-q")
        assert queued_after is not None
        assert queued_after.status == WorkflowStatus.PAUSED

        canc_loaded = await store.get_run("wf-c")
        assert canc_loaded is not None
        assert canc_loaded.status == WorkflowStatus.CANCELLED
        canc_stage = canc_loaded.stages[StageType.ISSUE_ANALYSIS]
        assert canc_stage.status == StageStatus.CANCELLED

        run_loaded = await store.get_run("wf-r")
        assert run_loaded is not None
        assert run_loaded.status == WorkflowStatus.PAUSED
        run_stage = run_loaded.stages[StageType.ISSUE_ANALYSIS]
        assert run_stage.status == StageStatus.PENDING
    finally:
        store.close()


@pytest.mark.anyio
async def test_startup_reconciliation_fails_unsafe_release_skips_active_lock(
    tmp_path: Path,
) -> None:
    """CONTROLLED_RELEASE crash fails; active DB lock skips reconciliation."""
    db_path = tmp_path / "reconcile_unsafe.db"
    store = SqliteWorkflowStore(db_path=db_path)

    try:
        r_rel = WorkflowRun(
            workflow_id="wf-rel-crash",
            status=WorkflowStatus.RUNNING,
            requested_by="dev",
            repository_reference="repo",
            issue_reference="iss",
            current_stage=StageType.CONTROLLED_RELEASE,
        )
        r_rel.stages[StageType.CONTROLLED_RELEASE] = WorkflowStage(
            stage_type=StageType.CONTROLLED_RELEASE,
            status=StageStatus.RUNNING,
            order=9,
        )
        await store.save(
            r_rel,
            WorkflowContext(
                workflow_id="wf-rel-crash",
                repository_id="repo",
                issue_reference="iss",
            ),
        )

        r_live = WorkflowRun(
            workflow_id="wf-live-worker",
            status=WorkflowStatus.RUNNING,
            requested_by="dev",
            repository_reference="repo",
            issue_reference="iss",
        )
        await store.save(
            r_live,
            WorkflowContext(
                workflow_id="wf-live-worker",
                repository_id="repo",
                issue_reference="iss",
            ),
        )

        mgr = WorkflowRecoveryManager(store=store)
        async with store.lock("wf-live-worker", timeout_seconds=5.0):
            actions = await mgr.reconcile_interrupted_workflows()

        assert [a["workflow_id"] for a in actions] == ["wf-rel-crash"]
        rel_after = await store.get_run("wf-rel-crash")
        assert rel_after is not None
        assert rel_after.status == WorkflowStatus.FAILED
        assert rel_after.failed_stage == StageType.CONTROLLED_RELEASE
        rel_stage = rel_after.stages[StageType.CONTROLLED_RELEASE]
        assert rel_stage.status == StageStatus.FAILED

        live_after = await store.get_run("wf-live-worker")
        assert live_after is not None
        assert live_after.status == WorkflowStatus.RUNNING
    finally:
        store.close()


def test_fastapi_lifespan_startup_reconciles_interrupted_workflows(
    tmp_path: Path,
) -> None:
    """FastAPI lifespan automatically reconciles interrupted workflows."""
    db_path = tmp_path / "lifespan_wf.db"
    store = SqliteWorkflowStore(db_path=db_path)

    run = WorkflowRun(
        workflow_id="wf-boot-1",
        status=WorkflowStatus.QUEUED,
        requested_by="dev",
        repository_reference="repo",
        issue_reference="iss",
    )
    anyio.run(
        store.save,
        run,
        WorkflowContext(
            workflow_id="wf-boot-1",
            repository_id="repo",
            issue_reference="iss",
        ),
    )

    orch = OrchestrationService(store=store, stage_registry=StageRegistry())
    app.dependency_overrides[get_orchestration_service] = lambda: orch
    try:
        with TestClient(app):
            reconciled_run = anyio.run(store.get_run, "wf-boot-1")
            assert reconciled_run is not None
            assert reconciled_run.status == WorkflowStatus.PAUSED
            last_actor = reconciled_run.transition_history[-1].actor
            assert last_actor == "startup_reconciliation"
    finally:
        app.dependency_overrides.pop(get_orchestration_service, None)
        store.close()
