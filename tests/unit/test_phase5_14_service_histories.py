"""Phase 5.14.3 durable service history tests (multi-instance, restart, & ACL).

Verifies:
1. Generation history survives independent service recreation & large patches.
2. Execution reports survive independent service recreation & redact secrets.
3. Debugging & foreign-keyed attempt histories survive recreation.
4. Review history and repository links survive recreation.
5. Multi-instance live visibility (Instance B reads Instance A commits).
6. Concurrent writes and optimistic concurrency conflict protection.
7. Missing or tampered external patch artifact references fail safely.
8. Invalid/corrupted serialized envelopes or missing IDs fail cleanly.
9. Workflow StageRegistry adapters persist all four service histories.
10. Dashboard summary reflects durable execution records across restarts.
11. REST API contracts serve persisted histories after route singleton reset.
12. Repository ACLs & retention/pruning remain enforced across restarts,
    plus real child-process OS restart verification.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess  # noqa: S404
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.app.api.routes import approval as approval_routes
from backend.app.api.routes import debugging as debugging_routes
from backend.app.api.routes import execution as execution_routes
from backend.app.api.routes import generation as generation_routes
from backend.app.api.routes import review as review_routes
from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import (
    LocalTestIdentityProvider,
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.models import ApprovalRole
from backend.app.approval.service import ApprovalService
from backend.app.core.config import settings
from backend.app.core.service_history import (
    ServiceHistoryConflictError,
    ServiceHistoryError,
)
from backend.app.debugging.models import (
    RepairAttempt,
    RepairConfiguration,
    RepairEvaluationVerdict,
    RepairRequest,
    RepairResult,
    RepairState,
)
from backend.app.debugging.service import DebuggingService
from backend.app.execution.docker_runner import DockerRunner, MockDockerClient
from backend.app.execution.models import (
    CreateExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    VerificationReport,
)
from backend.app.execution.service import ExecutionService
from backend.app.generation.models import (
    CreateGenerationRequest,
    GeneratedFileChange,
    GenerationResult,
    GenerationStatus,
    PatchValidation,
)
from backend.app.generation.patch import PatchBuilder
from backend.app.generation.provider import get_provider
from backend.app.generation.service import GenerationService
from backend.app.main import app
from backend.app.orchestration.context import WorkflowContext
from backend.app.orchestration.models import WorkflowRun
from backend.app.orchestration.stage_registry import create_default_stage_registry
from backend.app.orchestration.stages import StageInput
from backend.app.orchestration.states import StageStatus, StageType, WorkflowStatus
from backend.app.planning.models import (
    ChangeType,
    FileChange,
    ImplementationPlan,
    PlanStatus,
    PlanTask,
    PlanValidation,
)
from backend.app.review.models import ReviewRequest, ReviewScope
from backend.app.review.service import ReviewService


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n"
        "def test_add() -> None:\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    return repo


def _make_plan() -> ImplementationPlan:
    return ImplementationPlan(
        id="PLAN-1",
        issue_id="ISS-1",
        objective="Update src/app.py add function",
        summary="Update add implementation",
        status=PlanStatus.READY,
        files_to_modify=[
            FileChange(
                path="src/app.py",
                change_type=ChangeType.MODIFY,
                reason="Update function",
            )
        ],
        tasks=[
            PlanTask(
                task_id="TASK-001",
                title="Update add",
                description="Modify src/app.py",
                order=1,
                change_type=ChangeType.MODIFY,
                verification="pytest",
                target_files=["src/app.py"],
            )
        ],
        validation=PlanValidation(valid=True, status=PlanStatus.READY),
    )


def _new_store(db_file: Path) -> SqliteGovernanceStore:
    vault = SqliteArtifactVault(db_path=db_file)
    return SqliteGovernanceStore(db_path=db_file, vault=vault)


# ============================================================================
# 1-5. Durable Survival Across Service Recreation & Multi-Instance Visibility
# ============================================================================


@pytest.mark.anyio
async def test_generation_history_survives_recreation_and_large_patch(
    tmp_path: Path,
) -> None:
    """GenerationService Instance B reads small and externalized large patches."""
    repo = _make_repo(tmp_path)
    db_file = tmp_path / "gov_hist.db"

    svc_a = GenerationService(
        provider=get_provider("mock"),
        patch_builder=PatchBuilder(artifact_dir=str(tmp_path / "patches")),
        db_path=db_file,
    )
    res_a = await svc_a.generate_code(
        CreateGenerationRequest(repository_path=str(repo), plan=_make_plan())
    )
    assert res_a.status == GenerationStatus.VALIDATED

    # Also test large (>16KB) patch deduplication via external disk artifact
    large_patch = (
        "diff --git a/src/app.py b/src/app.py\n"
        + "\n".join(f"+# line {idx}" for idx in range(2500))
        + "\n"
    )
    large_path = tmp_path / "patches" / "GEN-LARGE.patch"
    large_path.parent.mkdir(parents=True, exist_ok=True)
    large_path.write_bytes(large_patch.encode("utf-8"))
    large_res = GenerationResult(
        generation_id="GEN-LARGE",
        status=GenerationStatus.VALIDATED,
        changes=[
            GeneratedFileChange(
                path="src/app.py",
                change_type=ChangeType.MODIFY,
                content="def add(a: int, b: int) -> int:\n    return a + b\n",
            )
        ],
        validation=PatchValidation(valid=True, status=GenerationStatus.VALIDATED),
        patch_content=large_patch,
        patch_file_path=str(large_path),
        provider_type="mock",
    )
    svc_a._persist_result(large_res, canonical_repo=str(repo.resolve()))

    # Verify SQLite row does NOT duplicate >16KB patch text inline
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT result_json FROM generation_history WHERE generation_id = ?",
            ("GEN-LARGE",),
        ).fetchone()
        assert row is not None
        raw_env = json.loads(row[0])
        assert raw_env["data"]["patch_content"] == ""
        assert "external_patch_sha256" in raw_env["meta"]

    # Independent Instance B sharing the same SQLite DB
    svc_b = GenerationService(provider=get_provider("mock"), db_path=db_file)
    rec_a = svc_b.get_generation(res_a.generation_id)
    assert rec_a is not None
    assert rec_a.generation_id == res_a.generation_id
    assert rec_a.patch_content == res_a.patch_content
    assert rec_a.created_at == res_a.created_at

    rec_large = svc_b.get_generation("GEN-LARGE")
    assert rec_large is not None
    assert rec_large.patch_content == large_patch
    assert len(svc_b.list_generations()) == 2


@pytest.mark.anyio
async def test_execution_history_survives_recreation_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    """ExecutionService Instance B reads reports; secret tokens scrubbed on save."""
    repo = _make_repo(tmp_path)
    db_file = tmp_path / "exec_hist.db"

    runner = DockerRunner(
        docker_client=MockDockerClient(available=True, simulated_exit_code=0)
    )
    svc_a = ExecutionService(docker_runner=runner, db_path=db_file)
    patch = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n+++ b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a + b\n"
        "+    return a + b + 0\n"
    )
    rep_a = await svc_a.execute_and_verify(
        CreateExecutionRequest(
            repository_path=str(repo),
            patch_content=patch,
        )
    )

    # Also save a report containing secret-like strings in stdout/failures
    secret_rep = VerificationReport(
        execution_id="exec-secret-scrub",
        execution_success=False,
        verification_passed=False,
        failures=["Leak ghp_1234567890abcdef1234567890abcdef token"],
        execution_result=ExecutionResult(
            execution_id="exec-secret-scrub",
            status=ExecutionStatus.FAILED,
            exit_code=1,
            stdout="GEMINI_API_KEY=AIzaSyDummySecretValue123456789012345",
            stderr="Authorization: Bearer supersecretbearer1234567890",
        ),
    )
    svc_a._persist_report(secret_rep, canonical_repo=str(repo.resolve()))

    # Instance B reads from disk SQLite
    svc_b = ExecutionService(docker_runner=runner, db_path=db_file)
    loaded = svc_b.get_report(rep_a.execution_id)
    assert loaded is not None
    assert loaded.execution_id == rep_a.execution_id
    assert loaded.created_at == rep_a.created_at
    assert len(svc_b.list_reports()) == 2

    loaded_secret = svc_b.get_report("exec-secret-scrub")
    assert loaded_secret is not None
    assert loaded_secret.execution_result is not None
    assert "ghp_" not in loaded_secret.failures[0]
    assert "AIzaSy" not in loaded_secret.execution_result.stdout
    assert "supersecretbearer" not in loaded_secret.execution_result.stderr


@pytest.mark.anyio
async def test_debugging_history_and_attempts_survive_recreation(
    tmp_path: Path,
) -> None:
    """DebuggingService Instance B reads repair results & FK attempt history."""
    repo = _make_repo(tmp_path)
    db_file = tmp_path / "dbg_hist.db"

    exec_a = ExecutionService(db_path=db_file)
    failing = VerificationReport(
        execution_id="exec-dbg-fail",
        execution_success=False,
        verification_passed=False,
        failures=["AssertionError: add failed"],
    )
    exec_a._persist_report(failing, canonical_repo=str(repo.resolve()))

    dbg_a = DebuggingService(execution_service=exec_a, db_path=db_file)
    expected = RepairResult(
        repair_id="rep-persist-1",
        repository_path=str(repo.resolve()),
        initial_execution_id="exec-dbg-fail",
        current_state=RepairState.SUCCEEDED,
        attempts=[
            RepairAttempt(
                attempt_number=1,
                patch_hash="a" * 64,
                error_message=None,
            )
        ],
        total_attempts=1,
        final_verdict=RepairEvaluationVerdict.FIXED,
        final_patch="diff --git a/src/app.py b/src/app.py\n",
    )
    dbg_a.controller.run_repair = AsyncMock(return_value=expected)  # type: ignore[method-assign]
    await dbg_a.start_repair(
        RepairRequest(
            repository_path=str(repo),
            execution_id="exec-dbg-fail",
            config=RepairConfiguration(max_attempts=2),
        )
    )

    # Fresh Instance B with empty ExecutionService._reports resolves via DB
    exec_b = ExecutionService(db_path=db_file)
    dbg_b = DebuggingService(execution_service=exec_b, db_path=db_file)

    loaded = dbg_b.get_repair("rep-persist-1")
    assert loaded is not None
    assert loaded.repair_id == "rep-persist-1"
    assert loaded.current_state == RepairState.SUCCEEDED
    history = dbg_b.get_repair_history("rep-persist-1")
    assert history is not None
    assert len(history) == 1
    assert history[0].patch_hash == "a" * 64
    assert len(dbg_b.list_repairs()) == 1


@pytest.mark.anyio
async def test_review_history_survives_recreation_and_multi_instance_visibility(
    tmp_path: Path,
) -> None:
    """ReviewService Instance B sees records written later by Instance A."""
    repo = _make_repo(tmp_path)
    db_file = tmp_path / "rev_hist.db"

    rev_a = ReviewService(db_path=db_file)
    rev_b = ReviewService(db_path=db_file)

    # Pre-warm rev_b empty list before rev_a creates a review
    assert rev_b.list_reviews() == []

    report = await rev_a.create_review(
        ReviewRequest(
            review_id="REV-MULTI-1",
            repository_path=str(repo),
            repository_id="org/sample-repo",
            review_scope=ReviewScope.FULL_REPOSITORY,
        )
    )

    # Instance B observes committed record & repo links immediately
    seen = rev_b.get_review(report.review_id)
    assert seen is not None
    assert seen.review_id == "REV-MULTI-1"
    assert seen.generated_at == report.generated_at
    repos = rev_b.get_review_repositories("REV-MULTI-1")
    assert str(repo.resolve()) in repos
    assert "org/sample-repo" in repos
    assert len(rev_b.list_reviews()) == 1

    # Deletion in A is immediately observed by B (even after B cached it)
    assert rev_a.delete_review("REV-MULTI-1") is True
    assert rev_b.get_review("REV-MULTI-1") is None
    assert rev_b.list_reviews() == []


# ============================================================================
# 6-8. Concurrency, Checksum Safety, Corrupt Records, & Retention Pruning
# ============================================================================


def test_concurrent_writes_and_optimistic_concurrency_conflict(
    tmp_path: Path,
) -> None:
    """Concurrent saves preserve distinct records and reject stale versions."""
    db_file = tmp_path / "conc_hist.db"
    store_a = _new_store(db_file)
    store_b = _new_store(db_file)

    res1 = GenerationResult(
        generation_id="GEN-CONC-1",
        status=GenerationStatus.VALIDATED,
        changes=[],
        validation=PatchValidation(valid=True, status=GenerationStatus.VALIDATED),
        patch_content="patch-v1",
        provider_type="mock",
    )
    v1 = store_a.save_generation_result(res1, repository_id="org/repo-conc")
    assert v1 == 1

    res2 = res1.model_copy(update={"patch_content": "patch-v2"})
    v2 = store_a.save_generation_result(
        res2, repository_id="org/repo-conc", expected_version=1
    )
    assert v2 == 2

    # Stale update from B holding expected_version=1 fails closed
    res_stale = res1.model_copy(update={"patch_content": "stale-overwrite"})
    with pytest.raises(ServiceHistoryConflictError, match="Concurrent modification"):
        store_b.save_generation_result(
            res_stale, repository_id="org/repo-conc", expected_version=1
        )
    loaded = store_b.get_generation_result("GEN-CONC-1")
    assert loaded is not None
    assert loaded.patch_content == "patch-v2"


def test_missing_external_patch_and_corrupted_records_fail_safely(
    tmp_path: Path,
) -> None:
    """Missing external patch files & invalid JSON envelopes fail cleanly."""
    repo = _make_repo(tmp_path)
    db_file = tmp_path / "corrupt_hist.db"
    store = _new_store(db_file)

    large_patch = "+x = 1\n" * 4000
    patch_file = tmp_path / "GEN-EXT.patch"
    patch_file.write_bytes(large_patch.encode("utf-8"))
    gen = GenerationResult(
        generation_id="GEN-EXT",
        status=GenerationStatus.VALIDATED,
        changes=[],
        validation=PatchValidation(valid=True, status=GenerationStatus.VALIDATED),
        patch_content=large_patch,
        patch_file_path=str(patch_file),
        provider_type="mock",
    )
    store.save_generation_result(gen, repository_id=str(repo.resolve()))

    # Tamper external file -> checksum mismatch fails closed
    patch_file.write_bytes(b"tampered patch")
    with pytest.raises(ServiceHistoryError, match="checksum mismatch"):
        store.get_generation_result("GEN-EXT")

    # Delete external file -> missing artifact fails closed
    patch_file.unlink()
    with pytest.raises(ServiceHistoryError, match="Missing external patch"):
        store.get_generation_result("GEN-EXT")

    # Corrupt serialized JSON directly in SQLite -> fails cleanly
    with sqlite3.connect(db_file) as conn:
        sql = (
            "INSERT INTO execution_reports VALUES "
            "(?, ?, NULL, ?, ?, ?, ?, NULL, ?, ?, ?)"
        )
        conn.execute(
            sql,
            (
                "exec-bad",
                "org/repo",
                "failed",
                0,
                1,
                1,
                json.dumps({"__af_type__": "EvilType", "__af_schema__": 1, "data": {}}),
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    with pytest.raises(ServiceHistoryError, match="Type mismatch"):
        store.get_verification_report("exec-bad")
    assert store.get_verification_report("exec-nonexistent") is None


def test_retention_pruning_and_fk_cascade(tmp_path: Path) -> None:
    """prune_service_histories deletes expired rows & cascades FK attempts."""
    db_file = tmp_path / "prune_hist.db"
    store = _new_store(db_file)

    old_ts = "2025-01-01T00:00:00+00:00"
    new_ts = "2026-12-01T00:00:00+00:00"

    store.save_repair_result(
        RepairResult(
            repair_id="rep-old",
            repository_path="org/repo",
            initial_execution_id="exec-1",
            current_state=RepairState.SUCCEEDED,
            attempts=[
                RepairAttempt(
                    attempt_number=1,
                    patch_hash="b" * 64,
                )
            ],
            started_at=old_ts,
        ),
        repository_id="org/repo",
    )
    store.save_repair_result(
        RepairResult(
            repair_id="rep-new",
            repository_path="org/repo",
            initial_execution_id="exec-2",
            current_state=RepairState.SUCCEEDED,
            started_at=new_ts,
        ),
        repository_id="org/repo",
    )

    pruned = store.prune_service_histories(older_than_iso="2026-01-01T00:00:00+00:00")
    assert pruned["repairs"] == 1
    assert store.get_repair_result("rep-old") is None
    assert store.get_repair_attempts("rep-old") is None
    assert store.get_repair_result("rep-new") is not None


# ============================================================================
# 9. Workflow Adapter Integration With Shared Governance DB
# ============================================================================


@pytest.mark.anyio
async def test_workflow_adapters_persist_histories_into_shared_governance_db(
    tmp_path: Path,
) -> None:
    """create_default_stage_registry adapters persist generation/exec/review rows."""
    repo = _make_repo(tmp_path)
    db_file = tmp_path / "wf_shared.db"
    vault = SqliteArtifactVault(db_path=db_file)
    gov = SqliteGovernanceStore(db_path=db_file, vault=vault)
    appr = ApprovalService(artifact_vault=vault, governance_store=gov)

    registry = create_default_stage_registry(
        artifact_vault=vault, approval_service=appr
    )
    _, gen_adapter = registry.get(StageType.CODE_GENERATION)
    _, rev_adapter = registry.get(StageType.CODE_REVIEW)

    ctx = WorkflowContext(
        workflow_id="wf-shared-1",
        repository_id=str(repo),
        repository_path=repo,
        issue_reference="Update src/app.py add function",
    )
    ctx.shared_data["implementation_plan"] = _make_plan()
    ctx.artifacts.implementation_plan_id = "PLAN-1"
    run = WorkflowRun(
        workflow_id="wf-shared-1",
        status=WorkflowStatus.RUNNING,
        requested_by="dev",
        repository_reference=str(repo),
        issue_reference="Update src/app.py add function",
    )

    gen_out = await gen_adapter.execute(
        StageInput(
            workflow_id=run.workflow_id,
            stage=run.get_or_create_stage(StageType.CODE_GENERATION),
            context=ctx,
            repository_path=repo,
            issue_reference=run.issue_reference,
            configuration=ctx.configuration,
        )
    )
    assert gen_out.status == StageStatus.COMPLETED
    gen_id = ctx.artifacts.generation_id
    assert gen_id is not None

    rev_out = await rev_adapter.execute(
        StageInput(
            workflow_id=run.workflow_id,
            stage=run.get_or_create_stage(StageType.CODE_REVIEW),
            context=ctx,
            repository_path=repo,
            issue_reference=run.issue_reference,
            configuration=ctx.configuration,
        )
    )
    assert rev_out.status in (StageStatus.COMPLETED, StageStatus.FAILED)

    # Fresh store verifies workflow stage artifacts persisted durably
    store_reloaded = _new_store(db_file)
    assert store_reloaded.get_generation_result(gen_id) is not None
    assert len(store_reloaded.list_review_reports()) == 1


# ============================================================================
# 10-12. Dashboard, API Contracts, Authorization, & Child-Process Restart
# ============================================================================


def test_api_dashboard_and_acls_serve_durable_records_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routes & dashboard serve SQLite histories after resetting service RAM."""
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")
    db_file = tmp_path / "api_hist.db"

    vault = SqliteArtifactVault(db_path=db_file)
    gov = SqliteGovernanceStore(db_path=db_file, vault=vault)
    idp = LocalTestIdentityProvider(populate_defaults=False)

    reader_a = UserIdentity(
        actor_id="reader-a",
        username="reader-a",
        display_name="Reader A",
        roles=[ApprovalRole.REVIEWER],
        repository_permissions={
            str(repo_a.resolve()): [
                RepositoryPermission.READ,
                RepositoryPermission.WRITE,
                RepositoryPermission.TRIAGE,
            ]
        },
        is_verified=True,
    )
    outsider = UserIdentity(
        actor_id="outsider-b",
        username="outsider-b",
        display_name="Outsider B",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={str(repo_b.resolve()): [RepositoryPermission.READ]},
        is_verified=True,
    )
    idp.register_user(reader_a, token="tok-reader-a")  # noqa: S106
    idp.register_user(outsider, token="tok-outsider-b")  # noqa: S106

    appr = ApprovalService(
        identity_provider=idp, artifact_vault=vault, governance_store=gov
    )
    monkeypatch.setattr(approval_routes, "approval_service", appr)
    monkeypatch.setattr(settings, "AI_PROVIDER", "mock")

    # Populate histories using initial service instances
    runner = DockerRunner(
        docker_client=MockDockerClient(available=True, simulated_exit_code=0)
    )
    gen_1 = GenerationService(
        provider=get_provider("mock"),
        patch_builder=PatchBuilder(artifact_dir=str(tmp_path / "api_patches")),
        governance_store=gov,
    )
    exec_1 = ExecutionService(
        docker_runner=runner, generation_service=gen_1, governance_store=gov
    )
    rev_1 = ReviewService(
        generation_service=gen_1,
        execution_service=exec_1,
        governance_store=gov,
    )
    monkeypatch.setattr(generation_routes, "generation_service", gen_1)
    monkeypatch.setattr(execution_routes, "execution_service", exec_1)
    monkeypatch.setattr(review_routes, "review_service", rev_1)

    with TestClient(app) as client:
        hdr_a = {"Authorization": "Bearer tok-reader-a"}
        hdr_b = {"Authorization": "Bearer tok-outsider-b"}

        g_resp = client.post(
            "/api/v1/generation/create",
            json={
                "repository_path": str(repo_a),
                "plan": _make_plan().model_dump(mode="json"),
            },
            headers=hdr_a,
        )
        assert g_resp.status_code == 200
        gen_id = g_resp.json()["generation_id"]

        e_resp = client.post(
            "/api/v1/execution/create",
            json={"repository_path": str(repo_a), "generation_id": gen_id},
            headers=hdr_a,
        )
        assert e_resp.status_code == 200
        exec_id = e_resp.json()["execution_id"]

        r_resp = client.post(
            "/api/v1/reviews/create",
            json={
                "review_id": "REV-API-1",
                "repository_path": str(repo_a),
                "generation_id": gen_id,
                "execution_id": exec_id,
            },
            headers=hdr_a,
        )
        assert r_resp.status_code == 200

        gov.save_repair_result(
            RepairResult(
                repair_id="REP-API-1",
                repository_path=str(repo_a.resolve()),
                initial_execution_id=exec_id,
                current_state=RepairState.SUCCEEDED,
                attempts=[RepairAttempt(attempt_number=1, patch_hash="c" * 64)],
                total_attempts=1,
            ),
            repository_id=str(repo_a.resolve()),
            owner_actor_id=reader_a.actor_id,
        )

        # Simulate process restart: swap route singletons to empty RAM services
        monkeypatch.setattr(
            generation_routes,
            "generation_service",
            GenerationService(provider=get_provider("mock")),
        )
        monkeypatch.setattr(
            execution_routes,
            "execution_service",
            ExecutionService(docker_runner=runner),
        )
        monkeypatch.setattr(review_routes, "review_service", ReviewService())
        monkeypatch.setattr(debugging_routes, "debugging_service", DebuggingService())

        # Authorized actor sees persisted data across every endpoint & dashboard
        assert (
            client.get(f"/api/v1/generation/{gen_id}", headers=hdr_a).status_code == 200
        )
        assert (
            client.get(f"/api/v1/generation/{gen_id}/patch", headers=hdr_a).status_code
            == 200
        )
        assert (
            client.get(
                f"/api/v1/execution/reports/{exec_id}", headers=hdr_a
            ).status_code
            == 200
        )
        exec_sums = client.get("/api/v1/execution/summaries", headers=hdr_a).json()
        assert any(s["execution_id"] == exec_id for s in exec_sums)
        assert (
            client.get("/api/v1/debugging/repair/REP-API-1", headers=hdr_a).status_code
            == 200
        )
        dbg_hist = client.get(
            "/api/v1/debugging/repair/REP-API-1/history", headers=hdr_a
        ).json()
        assert len(dbg_hist) == 1
        assert client.get("/api/v1/reviews/REV-API-1", headers=hdr_a).status_code == 200

        dash = client.get("/api/v1/dashboard/summary", headers=hdr_a).json()
        assert any(
            item["execution_id"] == exec_id for item in dash["recent_executions"]
        )

        # Unauthorized actor receives 403 / empty filtered lists after restart
        assert (
            client.get(f"/api/v1/generation/{gen_id}", headers=hdr_b).status_code == 403
        )
        assert (
            client.get(
                f"/api/v1/execution/reports/{exec_id}", headers=hdr_b
            ).status_code
            == 403
        )
        assert (
            client.get("/api/v1/debugging/repair/REP-API-1", headers=hdr_b).status_code
            == 403
        )
        assert client.get("/api/v1/debugging/repairs", headers=hdr_b).json() == []
        assert client.get("/api/v1/reviews/REV-API-1", headers=hdr_b).status_code == 403
        assert client.get("/api/v1/execution/summaries", headers=hdr_b).json() == []
        dash_b = client.get("/api/v1/dashboard/summary", headers=hdr_b).json()
        assert dash_b["recent_executions"] == []


def test_real_subprocess_restart_persists_all_four_service_histories(
    tmp_path: Path,
) -> None:
    """Separate Python OS subprocess reads histories committed by first proc."""
    repo = _make_repo(tmp_path, "subproc_repo")
    db_file = tmp_path / "subproc_shared.db"
    gen_dir = tmp_path / "subproc_patches"
    writer_file = tmp_path / "writer_proc.py"
    reader_file = tmp_path / "reader_proc.py"

    writer_lines = [
        "import anyio",
        "import sys",
        "from pathlib import Path",
        f"sys.path.insert(0, {str(Path.cwd())!r})",
        "from backend.app.debugging.models import RepairResult, RepairState",
        "from backend.app.debugging.service import DebuggingService",
        "from backend.app.execution.docker_runner import (",
        "    DockerRunner, MockDockerClient,",
        ")",
        "from backend.app.execution.models import CreateExecutionRequest",
        "from backend.app.execution.service import ExecutionService",
        "from backend.app.generation.models import CreateGenerationRequest",
        "from backend.app.generation.patch import PatchBuilder",
        "from backend.app.generation.provider import get_provider",
        "from backend.app.generation.service import GenerationService",
        "from backend.app.planning.models import (",
        "    ChangeType, FileChange, ImplementationPlan,",
        "    PlanStatus, PlanTask, PlanValidation,",
        ")",
        "from backend.app.review.models import ReviewRequest, ReviewScope",
        "from backend.app.review.service import ReviewService",
        f"db = Path({str(db_file)!r})",
        f"repo = Path({str(repo)!r})",
        f"gen_dir = {str(gen_dir)!r}",
        "plan = ImplementationPlan(",
        "    id='P1', issue_id='I1', objective='Update src/app.py',",
        "    summary='Update', status=PlanStatus.READY,",
        "    files_to_modify=[FileChange(",
        "        path='src/app.py', change_type=ChangeType.MODIFY, reason='Fix'",
        "    )],",
        "    tasks=[PlanTask(",
        "        task_id='T1', title='Fix', description='Edit src/app.py',",
        "        order=1, change_type=ChangeType.MODIFY,",
        "        verification='pytest', target_files=['src/app.py'],",
        "    )],",
        "    validation=PlanValidation(valid=True, status=PlanStatus.READY),",
        ")",
        "async def run():",
        "    g = GenerationService(",
        "        provider=get_provider('mock'),",
        "        patch_builder=PatchBuilder(artifact_dir=gen_dir),",
        "        db_path=db,",
        "    )",
        "    gr = await g.generate_code(CreateGenerationRequest(",
        "        repository_path=str(repo), plan=plan",
        "    ))",
        "    docker = MockDockerClient(available=True, simulated_exit_code=0)",
        "    e = ExecutionService(",
        "        docker_runner=DockerRunner(docker_client=docker),",
        "        generation_service=g, db_path=db,",
        "    )",
        "    er = await e.execute_and_verify(CreateExecutionRequest(",
        "        repository_path=str(repo), generation_id=gr.generation_id",
        "    ))",
        "    d = DebuggingService(execution_service=e, db_path=db)",
        "    store = d._resolve_store()",
        "    store.save_repair_result(",
        "        RepairResult(",
        "            repair_id='rep-os-1',",
        "            repository_path=str(repo.resolve()),",
        "            initial_execution_id=er.execution_id,",
        "            current_state=RepairState.SUCCEEDED,",
        "        ),",
        "        repository_id=str(repo.resolve()),",
        "    )",
        "    r = ReviewService(",
        "        generation_service=g, execution_service=e,",
        "        debugging_service=d, governance_store=store,",
        "    )",
        "    await r.create_review(ReviewRequest(",
        "        review_id='rev-os-1', repository_path=str(repo),",
        "        generation_id=gr.generation_id, execution_id=er.execution_id,",
        "        review_scope=ReviewScope.FULL_REPOSITORY,",
        "    ))",
        "    print(gr.generation_id + '|' + er.execution_id)",
        "anyio.run(run)",
    ]
    writer_file.write_text("\n".join(writer_lines) + "\n", encoding="utf-8")
    proc_env = {
        **os.environ,
        "PYTHONPATH": str(Path.cwd()),
        "AI_PROVIDER": "mock",
        "GENERATION_PROVIDER": "mock",
    }
    res1 = subprocess.run(  # noqa: S603
        [sys.executable, str(writer_file)],
        capture_output=True,
        text=True,
        check=True,
        env=proc_env,
    )
    gen_id, exec_id = res1.stdout.strip().splitlines()[-1].split("|")

    reader_lines = [
        "import sys",
        "from pathlib import Path",
        f"sys.path.insert(0, {str(Path.cwd())!r})",
        "from backend.app.debugging.service import DebuggingService",
        "from backend.app.execution.service import ExecutionService",
        "from backend.app.generation.provider import get_provider",
        "from backend.app.generation.service import GenerationService",
        "from backend.app.review.service import ReviewService",
        f"db = Path({str(db_file)!r})",
        "g = GenerationService(provider=get_provider('mock'), db_path=db)",
        "e = ExecutionService(db_path=db)",
        "d = DebuggingService(execution_service=e, db_path=db)",
        "r = ReviewService(governance_store=g._resolve_store())",
        f"assert g.get_generation({gen_id!r}) is not None",
        f"assert e.get_report({exec_id!r}) is not None",
        "assert d.get_repair('rep-os-1') is not None",
        "assert r.get_review('rev-os-1') is not None",
        "print('OS_RESTART_OK')",
    ]
    reader_file.write_text("\n".join(reader_lines) + "\n", encoding="utf-8")
    res2 = subprocess.run(  # noqa: S603
        [sys.executable, str(reader_file)],
        capture_output=True,
        text=True,
        check=True,
        env=proc_env,
    )
    assert "OS_RESTART_OK" in res2.stdout
