"""Phase 5.14.4 deterministic artifact lifecycle & recovery chaos test suite.

Covers all 20 resilience, isolation, lease concurrency, TOCTOU safety,
Migration v5 backup/rollback, subprocess restart, and Docker-volume tests
using strictly isolated tmp_path directories and SQLite databases.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess  # noqa: S404
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.models import (
    ApprovalRequest,
    ApprovalStatus,
    ArtifactBinding,
)
from backend.app.core.db_maintenance import verify_sqlite_backup
from backend.app.core.lifecycle_reconciler import (
    FileLeaseLock,
    LifecycleReconciler,
    LifecycleReconciliationLockError,
    ReconciliationDecision,
    ReconciliationEvent,
)
from backend.app.execution.models import (
    ExecutionResult,
    ExecutionStatus,
    VerificationReport,
    WorkspaceMetadata,
)
from backend.app.execution.workspace import WorkspaceManager
from backend.app.generation.models import (
    GenerationResult,
    GenerationStatus,
    PatchValidation,
)
from backend.app.generation.patch import PatchBuilder
from backend.app.orchestration.context import WorkflowContext
from backend.app.orchestration.models import WorkflowRun
from backend.app.orchestration.states import WorkflowStatus
from backend.app.orchestration.storage import SqliteWorkflowStore


@pytest.fixture
def anyio_backend() -> str:
    """Use asyncio backend for deterministic anyio tests."""
    return "asyncio"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_generation_result(
    gen_id: str,
    patch_content: str,
    patch_file_path: str | None = None,
) -> GenerationResult:
    return GenerationResult(
        generation_id=gen_id,
        plan_id=f"plan-{gen_id}",
        issue_id=f"issue-{gen_id}",
        status=GenerationStatus.VALIDATED,
        provider_type="mock",
        patch_content=patch_content,
        validation=PatchValidation(
            valid=True,
            status=GenerationStatus.VALIDATED,
        ),
        patch_file_path=patch_file_path,
    )


def _make_verification_report(
    exec_id: str,
    ws_path: Path,
    *,
    passed: bool = True,
) -> VerificationReport:
    return VerificationReport(
        execution_id=exec_id,
        execution_success=passed,
        patch_applied=True,
        tests_executed=True,
        verification_passed=passed,
        execution_result=ExecutionResult(
            execution_id=exec_id,
            status=ExecutionStatus.COMPLETED if passed else ExecutionStatus.FAILED,
            workspace_metadata=WorkspaceMetadata(
                workspace_id=ws_path.name,
                workspace_path=str(ws_path),
                file_count=1,
                size_bytes=12,
            ),
        ),
    )


def _make_workflow(
    wf_id: str,
    ws_path: Path,
    *,
    status: WorkflowStatus,
    updated_at: datetime | None = None,
    passed: bool = True,
) -> tuple[WorkflowRun, WorkflowContext]:
    ctx = WorkflowContext(
        workflow_id=wf_id,
        repository_id="org/repo",
        issue_reference=f"ISS-{wf_id}",
    )
    ctx.shared_data["verification_report"] = _make_verification_report(
        f"exec-{wf_id}", ws_path, passed=passed
    )
    run = WorkflowRun(
        workflow_id=wf_id,
        repository_reference="org/repo",
        issue_reference=f"ISS-{wf_id}",
        requested_by="alice",
        status=status,
        last_updated_at=updated_at or datetime.now(UTC),
    )
    return run, ctx


def _make_approval_request(
    approval_id: str,
    repo_id: str,
    patch_hash: str,
    *,
    artifact_id: str | None = None,
    generation_id: str | None = None,
    execution_id: str | None = None,
    status: ApprovalStatus = ApprovalStatus.APPROVED,
) -> ApprovalRequest:
    binding = ArtifactBinding(
        patch_hash=patch_hash,
        artifact_id=artifact_id,
    )
    return ApprovalRequest(
        approval_id=approval_id,
        repository_id=repo_id,
        release_candidate_id=f"cand-{approval_id}",
        generation_id=generation_id,
        execution_id=execution_id,
        requested_by="alice",
        status=status,
        artifact_binding=binding,
        binding_seal=binding.compute_binding_seal(),
    )


def _build_env(tmp_path: Path, *, retention_seconds: int = 3600) -> dict[str, object]:
    db_file = tmp_path / "db" / "agentforge.db"
    gen_dir = tmp_path / "artifacts" / "generation"
    rep_dir = tmp_path / "artifacts" / "repair"
    quarantine_dir = tmp_path / "artifacts" / "_quarantine"
    ws_root = tmp_path / "workspaces"
    audit_log = tmp_path / "logs" / "reconcile.jsonl"
    lease_path = tmp_path / "workspaces" / ".reconcile.lock"
    gen_dir.mkdir(parents=True, exist_ok=True)
    rep_dir.mkdir(parents=True, exist_ok=True)
    ws_root.mkdir(parents=True, exist_ok=True)

    vault = SqliteArtifactVault(db_path=db_file)
    gov_store = SqliteGovernanceStore(db_path=db_file, vault=vault)
    wf_store = SqliteWorkflowStore(db_path=db_file)
    ws_manager = WorkspaceManager(workspace_root=ws_root)
    reconciler = LifecycleReconciler(
        workflow_store=wf_store,
        governance_store=gov_store,
        artifact_vault=vault,
        workspace_manager=ws_manager,
        generation_dir=gen_dir,
        repair_dir=rep_dir,
        quarantine_dir=quarantine_dir,
        audit_log_path=audit_log,
        lease_path=lease_path,
        workspace_retention_seconds=retention_seconds,
        temp_grace_seconds=60,
    )
    return {
        "db_file": db_file,
        "gen_dir": gen_dir,
        "rep_dir": rep_dir,
        "quarantine_dir": quarantine_dir,
        "ws_root": ws_root,
        "audit_log": audit_log,
        "lease_path": lease_path,
        "vault": vault,
        "gov_store": gov_store,
        "wf_store": wf_store,
        "ws_manager": ws_manager,
        "reconciler": reconciler,
    }


@pytest.mark.anyio
async def test_01_crash_after_patch_creation_before_db_registration(
    tmp_path: Path,
) -> None:
    """Crash after patch/temp write before DB save: quarantine & clean tmp."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    unreg_patch = gen_dir / "gen-crash-1.patch"
    unreg_patch.write_text("diff --git a/x.py b/x.py\n", encoding="utf-8")
    stale_tmp = gen_dir / ".gen-crash-1.patch.tmp"
    stale_tmp.write_text("partial", encoding="utf-8")
    old_ts = time.time() - 3600
    os.utime(stale_tmp, (old_ts, old_ts))

    summary = await reconciler.reconcile(dry_run=False)
    assert not unreg_patch.exists()
    quarantined = list(
        (env["quarantine_dir"] / "generation_patch").glob(
            "gen-crash-1.patch.*.quarantined"
        )
    )  # type: ignore[operator]
    assert len(quarantined) == 1
    assert not stale_tmp.exists()
    decisions = {e.decision for e in summary.events}
    assert ReconciliationDecision.QUARANTINED in decisions
    assert ReconciliationDecision.DELETED in decisions


@pytest.mark.anyio
async def test_02_crash_after_db_registration_before_workflow_checkpoint(
    tmp_path: Path,
) -> None:
    """Patch saved in generation_history without workflow checkpoint is retained."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    gov_store: SqliteGovernanceStore = env["gov_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    patch_text = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-pass\n+return 1\n"
    patch_file = Path(
        PatchBuilder(artifact_dir=gen_dir).save_artifact("gen-reg-only", patch_text)
    )
    gov_store.save_generation_result(
        _make_generation_result("gen-reg-only", patch_text, str(patch_file)),
        repository_id="org/repo",
    )

    summary = await reconciler.reconcile(dry_run=False)
    assert patch_file.is_file()
    assert any(
        e.resource_id == "gen-reg-only"
        and e.decision == ReconciliationDecision.RETAINED
        for e in summary.events
    )


@pytest.mark.anyio
async def test_03_missing_referenced_patch(tmp_path: Path) -> None:
    """DB generation record pointing to missing patch emits INTEGRITY_VIOLATION."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    gov_store: SqliteGovernanceStore = env["gov_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    missing_path = gen_dir / "gen-missing-file.patch"
    gov_store.save_generation_result(
        _make_generation_result("gen-missing-file", "diff", str(missing_path)),
        repository_id="org/repo",
    )

    summary = await reconciler.reconcile(dry_run=True)
    assert any(
        e.resource_id == "gen-missing-file"
        and e.decision == ReconciliationDecision.INTEGRITY_VIOLATION
        for e in summary.events
    )


@pytest.mark.anyio
async def test_04_corrupted_patch_checksum(tmp_path: Path) -> None:
    """Tampered patch bytes trigger INTEGRITY_VIOLATION cleanly."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    gov_store: SqliteGovernanceStore = env["gov_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    orig_patch = "--- a/m.py\n+++ b/m.py\n"
    patch_file = Path(
        PatchBuilder(artifact_dir=gen_dir).save_artifact("gen-tamper", orig_patch)
    )
    gov_store.save_generation_result(
        _make_generation_result("gen-tamper", orig_patch, str(patch_file)),
        repository_id="org/repo",
    )
    patch_file.write_text("TAMPERED CONTENT", encoding="utf-8")

    summary = await reconciler.reconcile(dry_run=False)
    assert patch_file.is_file()
    assert any(
        e.resource_id == "gen-tamper"
        and e.decision == ReconciliationDecision.INTEGRITY_VIOLATION
        for e in summary.events
    )


@pytest.mark.anyio
async def test_05_orphan_patch_detection_quarantine_and_dry_run(tmp_path: Path) -> None:
    """Dry-run predicts quarantine; live run quarantines gen & repair orphans."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    rep_dir: Path = env["rep_dir"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    orphan_gen = gen_dir / "gen-orphan.patch"
    orphan_rep = rep_dir / "rep-orphan.patch"
    orphan_gen.write_text("orphan-gen", encoding="utf-8")
    orphan_rep.write_text("orphan-rep", encoding="utf-8")

    dry = await reconciler.reconcile(dry_run=True)
    assert orphan_gen.is_file() and orphan_rep.is_file()
    assert dry.counts.get(ReconciliationDecision.WOULD_QUARANTINE.value) == 2

    live = await reconciler.reconcile(dry_run=False)
    assert not orphan_gen.exists() and not orphan_rep.exists()
    assert live.counts.get(ReconciliationDecision.QUARANTINED.value) == 2


@pytest.mark.anyio
async def test_06_artifact_still_referenced_by_approval(tmp_path: Path) -> None:
    """Patch bound via approval patch_hash stays retained without gen_history row."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    ws_root: Path = env["ws_root"]  # type: ignore[assignment]
    gov_store: SqliteGovernanceStore = env["gov_store"]  # type: ignore[assignment]
    vault: SqliteArtifactVault = env["vault"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    patch_text = "diff --git a/s.py b/s.py\n+safe = True\n"
    patch_file = Path(
        PatchBuilder(artifact_dir=gen_dir).save_artifact("gen-appr-bound", patch_text)
    )
    patch_hash = _sha256(patch_text)
    art = vault.store_patch_artifact(
        repository_id="org/repo",
        candidate_id="cand-1",
        patch_content=patch_text,
        owner_id="alice",
    )
    ws_dir = ws_root / "ws-appr-1"
    ws_dir.mkdir(parents=True)
    gov_store.save_verification_report(
        _make_verification_report("exec-appr-1", ws_dir),
        repository_id="org/repo",
    )
    gov_store.save_request(
        _make_approval_request(
            "appr-1",
            "org/repo",
            patch_hash,
            artifact_id=art.artifact_id,
            execution_id="exec-appr-1",
            status=ApprovalStatus.APPROVED,
        )
    )

    summary = await reconciler.reconcile(dry_run=False)
    assert patch_file.is_file()
    assert ws_dir.is_dir()
    assert any(
        e.resource_id == "gen-appr-bound"
        and e.decision == ReconciliationDecision.RETAINED
        for e in summary.events
    )
    assert any(
        e.resource_id == "ws-appr-1"
        and e.decision == ReconciliationDecision.SKIPPED_PROTECTED
        for e in summary.events
    )


@pytest.mark.anyio
async def test_07_artifact_still_referenced_by_controlled_release(
    tmp_path: Path,
) -> None:
    """Patch file referenced by a controlled release record is retained cleanly."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    gov_store: SqliteGovernanceStore = env["gov_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    patch_text = "diff --git a/r.py b/r.py\n+rel = 1\n"
    patch_file = Path(
        PatchBuilder(artifact_dir=gen_dir).save_artifact("gen-rel-bound", patch_text)
    )
    patch_hash = _sha256(patch_text)

    gov_store.reserve_release(
        repository_id="org/repo",
        approval_id="appr-rel-1",
        candidate_id="cand-rel-1",
        dry_run=False,
        patch_hash=patch_hash,
        artifact_id="art-rel-1",
        idempotency_key="idem-rel-1",
        release_branch="agentforge/cand-rel-1",
        lease_ttl_seconds=300,
    )

    summary = await reconciler.reconcile(dry_run=False)
    assert patch_file.is_file()
    assert any(
        e.resource_id == "gen-rel-bound"
        and e.decision == ReconciliationDecision.RETAINED
        for e in summary.events
    )


@pytest.mark.anyio
async def test_08_cleanup_during_active_workflow_and_toctou_lock(
    tmp_path: Path,
) -> None:
    """Active/locked workspaces survive reconciliation past retention."""
    env = _build_env(tmp_path, retention_seconds=10)
    ws_root: Path = env["ws_root"]  # type: ignore[assignment]
    wf_store: SqliteWorkflowStore = env["wf_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    ws_active = ws_root / "ws-active"
    ws_active.mkdir()
    old_ts = time.time() - 5000
    os.utime(ws_active, (old_ts, old_ts))

    run, ctx = _make_workflow("wf-active", ws_active, status=WorkflowStatus.RUNNING)
    await wf_store.save(run, ctx)

    # Also create a COMPLETED workspace whose lock is active during reconciliation
    ws_toctou = ws_root / "ws-toctou"
    ws_toctou.mkdir()
    os.utime(ws_toctou, (old_ts, old_ts))
    run_t, ctx_t = _make_workflow(
        "wf-toctou",
        ws_toctou,
        status=WorkflowStatus.COMPLETED,
        updated_at=datetime.now(UTC) - timedelta(hours=2),
    )
    await wf_store.save(run_t, ctx_t)
    async with wf_store.lock("wf-toctou", timeout_seconds=30.0):
        summary = await reconciler.reconcile(dry_run=False)
    assert ws_active.is_dir()
    assert ws_toctou.is_dir()
    decisions = {e.resource_id: e.decision for e in summary.events}
    assert decisions["ws-active"] == ReconciliationDecision.SKIPPED_PROTECTED
    assert decisions["ws-toctou"] == ReconciliationDecision.SKIPPED_PROTECTED


@pytest.mark.anyio
async def test_09_cleanup_during_paused_and_failed_workflows(tmp_path: Path) -> None:
    """PAUSED (waiting approval) and FAILED debugging workspaces are never deleted."""
    env = _build_env(tmp_path, retention_seconds=10)
    ws_root: Path = env["ws_root"]  # type: ignore[assignment]
    wf_store: SqliteWorkflowStore = env["wf_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    old_ts = time.time() - 5000
    for wf_id, status in (
        ("wf-paused", WorkflowStatus.PAUSED),
        ("wf-failed", WorkflowStatus.FAILED),
    ):
        ws = ws_root / f"ws-{wf_id}"
        ws.mkdir()
        os.utime(ws, (old_ts, old_ts))
        run, ctx = _make_workflow(
            wf_id,
            ws,
            status=status,
            updated_at=datetime.now(UTC) - timedelta(hours=2),
            passed=(status != WorkflowStatus.FAILED),
        )
        await wf_store.save(run, ctx)

    summary = await reconciler.reconcile(dry_run=False)
    assert (ws_root / "ws-wf-paused").is_dir()
    assert (ws_root / "ws-wf-failed").is_dir()
    decisions = {e.resource_id: e.decision for e in summary.events}
    assert decisions["ws-wf-paused"] == ReconciliationDecision.SKIPPED_PROTECTED
    assert decisions["ws-wf-failed"] == ReconciliationDecision.SKIPPED_PROTECTED


@pytest.mark.anyio
async def test_10_cleanup_of_expired_completed_workflow(tmp_path: Path) -> None:
    """Expired COMPLETED workspace is removed after retention; fresh one is retained."""
    env = _build_env(tmp_path, retention_seconds=300)
    ws_root: Path = env["ws_root"]  # type: ignore[assignment]
    wf_store: SqliteWorkflowStore = env["wf_store"]  # type: ignore[assignment]
    ws_manager: WorkspaceManager = env["ws_manager"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    ws_old = ws_root / "ws-done-old"
    ws_new = ws_root / "ws-done-new"
    ws_old.mkdir()
    ws_new.mkdir()
    old_ts = time.time() - 3600
    os.utime(ws_old, (old_ts, old_ts))

    for wf_id, ws, updated in (
        ("wf-done-old", ws_old, datetime.now(UTC) - timedelta(hours=1)),
        ("wf-done-new", ws_new, datetime.now(UTC)),
    ):
        run, ctx = _make_workflow(
            wf_id, ws, status=WorkflowStatus.COMPLETED, updated_at=updated
        )
        await wf_store.save(run, ctx)

    stale = ws_manager.find_stale_workspaces(retention_seconds=300)
    assert any(p.resolve() == ws_old.resolve() for p, _ in stale)

    dry = await reconciler.reconcile(dry_run=True)
    assert ws_old.is_dir()
    assert any(
        e.resource_id == "ws-done-old"
        and e.decision == ReconciliationDecision.WOULD_DELETE
        for e in dry.events
    )

    live = await reconciler.reconcile(dry_run=False)
    assert not ws_old.exists()
    assert ws_new.is_dir()
    decisions = {e.resource_id: e.decision for e in live.events}
    assert decisions["ws-done-old"] == ReconciliationDecision.DELETED
    assert decisions["ws-done-new"] == ReconciliationDecision.RETAINED


@pytest.mark.anyio
async def test_11_two_cleanup_workers_concurrently(tmp_path: Path) -> None:
    """Concurrent cleanup worker fails fast with LifecycleReconciliationLockError."""
    env = _build_env(tmp_path)
    lease_path: Path = env["lease_path"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    holder = FileLeaseLock(lease_path, ttl_seconds=300)
    holder.acquire()
    try:
        with pytest.raises(LifecycleReconciliationLockError):
            await reconciler.reconcile(dry_run=False)
    finally:
        holder.release()

    # Once released, next reconciler succeeds
    summary = await reconciler.reconcile(dry_run=False)
    assert summary.dry_run is False


@pytest.mark.anyio
async def test_12_repeated_idempotent_cleanup_execution(tmp_path: Path) -> None:
    """Repeated reconcile(dry_run=False) runs avoid double deletions."""
    env = _build_env(tmp_path, retention_seconds=60)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    (gen_dir / "gen-idem.patch").write_text("orphan", encoding="utf-8")
    first = await reconciler.reconcile(dry_run=False)
    second = await reconciler.reconcile(dry_run=False)
    assert first.counts.get(ReconciliationDecision.QUARANTINED.value) == 1
    assert second.counts.get(ReconciliationDecision.QUARANTINED.value, 0) == 0


def test_13_interrupted_workspace_creation_cleans_partial_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted WorkspaceManager.create_workspace cleans partial dir without leak."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "a.py").write_text("print(1)\n", encoding="utf-8")
    (repo_dir / "b.py").write_text("print(2)\n", encoding="utf-8")
    ws_root = tmp_path / "workspaces"
    ws_mgr = WorkspaceManager(workspace_root=ws_root)

    real_copy2 = __import__("shutil").copy2
    calls = {"count": 0}

    def _boom_copy2(src: Path, dst: Path, *args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("Simulated mid-copy crash")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr("backend.app.execution.workspace.shutil.copy2", _boom_copy2)
    with pytest.raises(RuntimeError, match="Simulated mid-copy crash"):
        ws_mgr.create_workspace(repo_dir, workspace_id="ws-partial-fail")

    assert not (ws_root / "ws-partial-fail").exists()


@pytest.mark.anyio
async def test_14_stale_uncertain_workspace_ownership_retained(tmp_path: Path) -> None:
    """Old workspace directory without verified completed workflow is never deleted."""
    env = _build_env(tmp_path, retention_seconds=10)
    ws_root: Path = env["ws_root"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    mystery_ws = ws_root / "ws-unknown-owner"
    mystery_ws.mkdir()
    (mystery_ws / "important.txt").write_text("keep me", encoding="utf-8")
    old_ts = time.time() - 99999
    os.utime(mystery_ws, (old_ts, old_ts))

    summary = await reconciler.reconcile(dry_run=False)
    assert mystery_ws.is_dir()
    assert any(
        e.resource_id == "ws-unknown-owner"
        and e.decision == ReconciliationDecision.SKIPPED_UNCERTAIN
        for e in summary.events
    )


def test_15_recovery_after_subprocess_restart(tmp_path: Path) -> None:
    """Separate child process recovers interrupted workflows safely."""
    env = _build_env(tmp_path, retention_seconds=10)
    db_file: Path = env["db_file"]  # type: ignore[assignment]
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    ws_root: Path = env["ws_root"]  # type: ignore[assignment]

    # Seed an interrupted RUNNING workflow + expired completed workspace + orphan patch
    script_seed = f"""
import asyncio, os, time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from backend.app.orchestration.context import WorkflowContext
from backend.app.orchestration.models import WorkflowRun
from backend.app.orchestration.states import WorkflowStatus
from backend.app.orchestration.storage import SqliteWorkflowStore
from backend.app.execution.models import (
    ExecutionResult,
    ExecutionStatus,
    VerificationReport,
    WorkspaceMetadata,
)

async def main():
    store = SqliteWorkflowStore(db_path={str(db_file)!r})
    ws_run = Path({str(ws_root)!r}) / "ws-crash-run"
    ws_done = Path({str(ws_root)!r}) / "ws-crash-done"
    ws_run.mkdir(parents=True, exist_ok=True)
    ws_done.mkdir(parents=True, exist_ok=True)
    old = time.time() - 5000
    os.utime(ws_done, (old, old))
    orphan_p = Path({str(gen_dir)!r}) / "gen-sub-orphan.patch"
    orphan_p.write_text("orphan", encoding="utf-8")

    old_upd = datetime.now(UTC) - timedelta(hours=1)
    for wf_id, st, ws, upd in [
        ("wf-sub-running", WorkflowStatus.RUNNING, ws_run, datetime.now(UTC)),
        ("wf-sub-done", WorkflowStatus.COMPLETED, ws_done, old_upd),
    ]:
        ctx = WorkflowContext(
            workflow_id=wf_id,
            repository_id="org/repo",
            issue_reference=f"ISS-{{wf_id}}",
        )
        ws_meta = WorkspaceMetadata(workspace_id=ws.name, workspace_path=str(ws))
        ctx.shared_data["verification_report"] = VerificationReport(
            execution_id=f"exec-{{wf_id}}",
            execution_success=True,
            patch_applied=True,
            tests_executed=True,
            verification_passed=True,
            execution_result=ExecutionResult(
                execution_id=f"exec-{{wf_id}}",
                status=ExecutionStatus.COMPLETED,
                workspace_metadata=ws_meta,
            ),
        )
        await store.save(
            WorkflowRun(
                workflow_id=wf_id,
                repository_reference="org/repo",
                issue_reference=f"ISS-{{wf_id}}",
                requested_by="alice",
                status=st,
                last_updated_at=upd,
            ),
            ctx,
        )

asyncio.run(main())
"""
    repo_root = str(Path(__file__).resolve().parents[2])
    subprocess.run([sys.executable, "-c", script_seed], check=True, cwd=repo_root)  # noqa: S603

    # Restart recovery in fresh second child process
    script_recover = f"""
import asyncio
from pathlib import Path
from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.core.lifecycle_reconciler import LifecycleReconciler
from backend.app.execution.workspace import WorkspaceManager
from backend.app.orchestration.recovery import WorkflowRecoveryManager
from backend.app.orchestration.states import WorkflowStatus
from backend.app.orchestration.storage import SqliteWorkflowStore

async def main():
    db = Path({str(db_file)!r})
    wf_store = SqliteWorkflowStore(db_path=db)
    await WorkflowRecoveryManager(store=wf_store).reconcile_interrupted_workflows()
    item = await wf_store.get("wf-sub-running")
    assert item is not None and item[0].status == WorkflowStatus.PAUSED

    vault = SqliteArtifactVault(db_path=db)
    gov = SqliteGovernanceStore(db_path=db, vault=vault)
    rec = LifecycleReconciler(
        workflow_store=wf_store,
        governance_store=gov,
        artifact_vault=vault,
        workspace_manager=WorkspaceManager(workspace_root={str(ws_root)!r}),
        generation_dir={str(gen_dir)!r},
        repair_dir={str(env["rep_dir"])!r},
        quarantine_dir={str(env["quarantine_dir"])!r},
        workspace_retention_seconds=10,
    )
    summary = await rec.reconcile(dry_run=False)
    assert not (Path({str(ws_root)!r}) / "ws-crash-done").exists()
    assert (Path({str(ws_root)!r}) / "ws-crash-run").is_dir()
    assert not Path({str(gen_dir)!r}, "gen-sub-orphan.patch").exists()

asyncio.run(main())
"""
    subprocess.run([sys.executable, "-c", script_recover], check=True, cwd=repo_root)  # noqa: S603


@pytest.mark.anyio
async def test_16_db_record_without_artifact(tmp_path: Path) -> None:
    """Approval pointing to nonexistent vault artifact reports INTEGRITY_VIOLATION."""
    env = _build_env(tmp_path)
    gov_store: SqliteGovernanceStore = env["gov_store"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    gov_store.save_request(
        _make_approval_request(
            "appr-missing-art",
            "org/repo",
            _sha256("missing-patch"),
            artifact_id="art-nonexistent",
        )
    )
    summary = await reconciler.reconcile(dry_run=True)
    assert any(
        e.resource_id == "appr-missing-art"
        and e.decision == ReconciliationDecision.INTEGRITY_VIOLATION
        for e in summary.events
    )


@pytest.mark.anyio
async def test_17_artifact_without_db_record_and_redacted_audit_log(
    tmp_path: Path,
) -> None:
    """Orphan patch creates JSONL ReconciliationEvent audit entry safely."""
    env = _build_env(tmp_path)
    gen_dir: Path = env["gen_dir"]  # type: ignore[assignment]
    audit_log: Path = env["audit_log"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    (gen_dir / "gen-unlinked.patch").write_text("diff\n", encoding="utf-8")
    summary = await reconciler.reconcile(dry_run=False)
    assert summary.counts.get(ReconciliationDecision.QUARANTINED.value) == 1
    assert audit_log.is_file()
    records = [
        ReconciliationEvent.model_validate_json(line)
        for line in audit_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.resource_id == "gen-unlinked" for r in records)


def test_18_migration_v5_interruption_rollback_backup_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-v5 upgrade creates verified backup; simulated v5 crash rolls back cleanly."""
    db_file = tmp_path / "upgrade_test.db"

    # Build a realistic pre-v5 database (versions 2, 3, 4 present; v5 absent)
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE schema_migrations "
        "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO schema_migrations (version, name, applied_at) "
        "VALUES (4, 'governance_store_v4', '2026-01-01T00:00:00+00:00')"
    )
    conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO legacy_marker (id, val) VALUES (1, 'preserved')")
    conn.commit()
    conn.close()

    # Simulate interruption mid-Migration-v5 inside init_service_history_schema
    import backend.app.approval.governance_store as gs_mod
    from backend.app.core import service_history as sh_mod

    orig_init_v5 = sh_mod.init_service_history_schema

    def _failing_v5(c: sqlite3.Connection) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS generation_history "
            "(generation_id TEXT PRIMARY KEY)"
        )
        raise RuntimeError("Simulated mid-Migration-v5 disk crash")

    monkeypatch.setattr(gs_mod, "init_service_history_schema", _failing_v5)
    with pytest.raises(RuntimeError, match="Simulated mid-Migration-v5 disk crash"):
        SqliteGovernanceStore(db_path=db_file)

    # 1. Verify pre-v5 backup was automatically created and verified
    backups = list(tmp_path.glob("upgrade_test.db.pre-v5.*.bak"))
    assert len(backups) == 1
    bak_info = verify_sqlite_backup(backups[0], require_manifest=True)
    assert bak_info["integrity_check"] == "ok"
    assert bak_info["manifest_verified"] is True

    # 2. Verify partial v5 DDL rolled back completely & legacy row survived
    check_conn = sqlite3.connect(db_file)
    gen_tbl = check_conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='generation_history'"
    ).fetchone()
    legacy_row = check_conn.execute(
        "SELECT val FROM legacy_marker WHERE id=1"
    ).fetchone()
    max_ver = check_conn.execute(
        "SELECT MAX(version) FROM schema_migrations"
    ).fetchone()[0]
    check_conn.close()
    assert gen_tbl is None
    assert legacy_row == ("preserved",)
    assert max_ver == 4

    # 3. Retry Migration v5 normally and verify clean completion
    monkeypatch.setattr(gs_mod, "init_service_history_schema", orig_init_v5)
    store = SqliteGovernanceStore(db_path=db_file)
    assert store.list_generation_results() == []
    check2 = sqlite3.connect(db_file)
    v5_row = check2.execute(
        "SELECT version FROM schema_migrations WHERE version=5"
    ).fetchone()
    check2.close()
    assert v5_row == (5,)


@pytest.mark.anyio
async def test_19_multiple_service_instances_sharing_storage(tmp_path: Path) -> None:
    """Independent service instances share storage safely."""
    env_a = _build_env(tmp_path)
    db_file: Path = env_a["db_file"]  # type: ignore[assignment]
    gen_dir: Path = env_a["gen_dir"]  # type: ignore[assignment]

    patch_text = "diff --git a/multi.py b/multi.py\n+x = 42\n"
    patch_file = Path(
        PatchBuilder(artifact_dir=gen_dir).save_artifact("gen-multi", patch_text)
    )
    gov_a: SqliteGovernanceStore = env_a["gov_store"]  # type: ignore[assignment]
    gov_a.save_generation_result(
        _make_generation_result("gen-multi", patch_text, str(patch_file)),
        repository_id="org/repo",
    )

    # Instance B opens fresh connections against same DB & dirs
    gov_b = SqliteGovernanceStore(db_path=db_file)
    wf_b = SqliteWorkflowStore(db_path=db_file)
    rec_b = LifecycleReconciler(
        workflow_store=wf_b,
        governance_store=gov_b,
        workspace_manager=WorkspaceManager(workspace_root=env_a["ws_root"]),  # type: ignore[arg-type]
        generation_dir=gen_dir,
        repair_dir=env_a["rep_dir"],  # type: ignore[arg-type]
        quarantine_dir=env_a["quarantine_dir"],  # type: ignore[arg-type]
        lease_path=env_a["lease_path"],  # type: ignore[arg-type]
    )
    summary = await rec_b.reconcile(dry_run=False)
    assert patch_file.is_file()
    assert any(
        e.resource_id == "gen-multi" and e.decision == ReconciliationDecision.RETAINED
        for e in summary.events
    )


@pytest.mark.anyio
async def test_20_recovery_after_cleanup_crash_and_scoped_docker_volumes(
    tmp_path: Path,
) -> None:
    """Expired lease recovers; only orphan agentforge-ws-* volumes removed."""
    env = _build_env(tmp_path)
    lease_path: Path = env["lease_path"]  # type: ignore[assignment]
    reconciler: LifecycleReconciler = env["reconciler"]  # type: ignore[assignment]

    # Simulate crashed worker leaving stale expired lease on disk
    lease_path.write_text(
        json.dumps(
            {
                "owner_id": "crashed-worker",
                "pid": 99999,
                "acquired_at": "2020-01-01T00:00:00+00:00",
                "expires_at": "2020-01-01T00:05:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    removed_volumes: list[str] = []
    mock_volumes = [
        "agentforge-ws-111111111111",  # orphaned per-execution -> delete
        "agentforge-ws-222222222222",  # active container mount -> protect
        "agentforge-db-volume",  # persistent DB volume -> never touch
    ]

    summary = await reconciler.reconcile(
        dry_run=False,
        clean_docker_volumes=True,
        docker_volume_lister=lambda: mock_volumes,
        docker_active_volumes_fn=lambda: {"agentforge-ws-222222222222"},
        docker_volume_remover=lambda v: removed_volumes.append(v) or True,
    )
    assert removed_volumes == ["agentforge-ws-111111111111"]
    assert not lease_path.exists()
    decisions = {e.resource_id: e.decision for e in summary.events}
    assert decisions["agentforge-ws-111111111111"] == ReconciliationDecision.DELETED
    assert (
        decisions["agentforge-ws-222222222222"]
        == ReconciliationDecision.SKIPPED_PROTECTED
    )
