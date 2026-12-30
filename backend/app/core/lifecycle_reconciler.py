"""Safe artifact, workspace, and lifecycle reconciliation engine.

Provides fail-closed, concurrency-safe, idempotent detection and cleanup
for orphaned temp files, unreferenced patch artifacts (quarantined rather
than deleted), missing/corrupted backing files, and expired completed
execution workspaces enforcing WORKSPACE_RETENTION_SECONDS.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess  # noqa: S404  # nosec B404
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.exceptions import ArtifactMismatchError, ArtifactVaultError
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.models import ApprovalStatus
from backend.app.core.config import settings
from backend.app.core.service_history import _redact_string
from backend.app.execution.workspace import WorkspaceManager
from backend.app.orchestration.states import TERMINAL_WORKFLOW_STATES, WorkflowStatus
from backend.app.orchestration.storage import WorkflowStore

logger = logging.getLogger(__name__)

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TEMP_PATCH_RE = re.compile(r"^\..*\.(patch\.tmp|tmp)$")
_PER_EXEC_VOLUME_RE = re.compile(r"^agentforge-ws-[0-9a-fA-F]{12}$")


class ReconciliationDecision(StrEnum):
    """Auditable outcome decision for a reconciled artifact or workspace."""

    RETAINED = "retained"
    QUARANTINED = "quarantined"
    WOULD_QUARANTINE = "would_quarantine"
    DELETED = "deleted"
    WOULD_DELETE = "would_delete"
    SKIPPED_LOCKED = "skipped_locked"
    SKIPPED_PROTECTED = "skipped_protected"
    SKIPPED_UNCERTAIN = "skipped_uncertain"
    INTEGRITY_VIOLATION = "integrity_violation"


class ReconciliationEvent(BaseModel):
    """Structured audit record emitted for each reconciled resource."""

    resource_id: str
    resource_type: str
    path_or_ref: str
    repository_id: str | None = None
    workflow_id: str | None = None
    decision: ReconciliationDecision
    reason: str
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    dry_run: bool = True
    failure_detail: str | None = None


class ReconciliationSummary(BaseModel):
    """Aggregate summary of a lifecycle reconciliation pass."""

    run_id: str = Field(default_factory=lambda: f"rec-{uuid.uuid4().hex[:12]}")
    dry_run: bool
    started_at: str
    completed_at: str
    events: list[ReconciliationEvent] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)


class LifecycleReconciliationLockError(Exception):
    """Raised when another cleanup worker holds an active unexpired lease."""


class _ReferenceSnapshot(BaseModel):
    """Authoritative set of protected patch paths, workspaces, and volumes."""

    protected_patch_paths: set[str] = Field(default_factory=set)
    protected_patch_hashes: set[str] = Field(default_factory=set)
    active_workspace_paths: set[str] = Field(default_factory=set)
    debugging_workspace_paths: set[str] = Field(default_factory=set)
    completed_workspace_map: dict[str, tuple[str, str, float]] = Field(
        default_factory=dict
    )
    active_volume_names: set[str] = Field(default_factory=set)
    protected_generation_ids: set[str] = Field(default_factory=set)
    protected_repair_ids: set[str] = Field(default_factory=set)


class FileLeaseLock:
    """Crash-recoverable filesystem lease preventing concurrent cleanup workers."""

    def __init__(
        self,
        lease_path: Path,
        *,
        ttl_seconds: float = 300.0,
    ) -> None:
        self.lease_path = lease_path
        self.ttl_seconds = ttl_seconds
        self.owner_id = uuid.uuid4().hex

    def acquire(self) -> None:
        """Acquire exclusive cleanup lease atomically; reclaim only expired leases."""
        self.lease_path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        payload = json.dumps(
            {
                "owner_id": self.owner_id,
                "acquired_at": now,
                "expires_at": now + self.ttl_seconds,
            }
        )
        for _ in range(2):
            try:
                fd = os.open(
                    str(self.lease_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                return
            except FileExistsError:
                try:
                    existing = json.loads(self.lease_path.read_text(encoding="utf-8"))
                    expires_at = float(existing.get("expires_at", 0.0))
                except Exception:
                    # Corrupted partial lease file from crash: treat as expired
                    expires_at = 0.0

                if expires_at > time.time():
                    raise LifecycleReconciliationLockError(
                        "Concurrent lifecycle reconciliation worker holds active lease."
                    ) from None

                # Expired or crashed lease: atomically move aside before retry
                stale_tmp = self.lease_path.with_name(f".stale-{uuid.uuid4().hex}.lock")
                try:
                    os.replace(self.lease_path, stale_tmp)
                    stale_tmp.unlink(missing_ok=True)
                except OSError as exc:
                    raise LifecycleReconciliationLockError(
                        "Another worker reclaimed expired reconciliation lease."
                    ) from exc

        raise LifecycleReconciliationLockError(
            "Unable to acquire lifecycle reconciliation lease."
        )

    def release(self) -> None:
        """Release lease only if owned by this worker."""
        try:
            existing = json.loads(self.lease_path.read_text(encoding="utf-8"))
            if existing.get("owner_id") == self.owner_id:
                self.lease_path.unlink(missing_ok=True)
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.warning("Failed releasing reconciliation lease cleanly: %s", exc)


class LifecycleReconciler:
    """Safe, reference-checked orphan artifact and workspace reconciler."""

    def __init__(
        self,
        *,
        workflow_store: WorkflowStore,
        governance_store: SqliteGovernanceStore,
        artifact_vault: SqliteArtifactVault | None = None,
        workspace_manager: WorkspaceManager | None = None,
        generation_dir: str | Path | None = None,
        repair_dir: str | Path | None = None,
        quarantine_dir: str | Path | None = None,
        audit_log_path: str | Path | None = None,
        lease_path: str | Path | None = None,
        workspace_retention_seconds: int | None = None,
        temp_grace_seconds: int = 60,
        lease_ttl_seconds: float = 300.0,
    ) -> None:
        self.workflow_store = workflow_store
        self.governance_store = governance_store
        self.artifact_vault = artifact_vault
        self.workspace_manager = workspace_manager or WorkspaceManager()
        self.generation_dir = Path(generation_dir or settings.GENERATION_ARTIFACT_DIR)
        self.repair_dir = Path(repair_dir or "agentforge-artifacts/repair")
        self.quarantine_dir = Path(
            quarantine_dir or (self.generation_dir.parent / "_quarantine")
        )
        self.audit_log_path = Path(audit_log_path) if audit_log_path else None
        self.lease_path = Path(
            lease_path or (self.workspace_manager.workspace_root / ".reconcile.lock")
        )
        self.workspace_retention_seconds = (
            workspace_retention_seconds
            if workspace_retention_seconds is not None
            else settings.WORKSPACE_RETENTION_SECONDS
        )
        self.temp_grace_seconds = temp_grace_seconds
        self.lease_ttl_seconds = lease_ttl_seconds

    @staticmethod
    def _canonical_path_str(raw: str | Path) -> str:
        return str(Path(raw).resolve())

    def _emit_event(
        self,
        events: list[ReconciliationEvent],
        *,
        resource_id: str,
        resource_type: str,
        path_or_ref: str,
        decision: ReconciliationDecision,
        reason: str,
        dry_run: bool,
        repository_id: str | None = None,
        workflow_id: str | None = None,
        failure_detail: str | None = None,
    ) -> None:
        clean_reason = _redact_string(reason)
        clean_failure = _redact_string(failure_detail) if failure_detail else None
        ev = ReconciliationEvent(
            resource_id=resource_id,
            resource_type=resource_type,
            path_or_ref=path_or_ref,
            repository_id=repository_id,
            workflow_id=workflow_id,
            decision=decision,
            reason=clean_reason,
            dry_run=dry_run,
            failure_detail=clean_failure,
        )
        events.append(ev)
        logger.info(
            "Reconciliation decision=%s type=%s id=%s dry_run=%s reason=%s",
            decision.value,
            resource_type,
            resource_id,
            dry_run,
            clean_reason,
        )
        if self.audit_log_path is not None:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log_path.open("a", encoding="utf-8") as handle:
                handle.write(ev.model_dump_json() + "\n")

    async def _collect_reference_snapshot(self) -> _ReferenceSnapshot:
        """Collect authoritative protected references across workflows & governance.

        Raises any DB/validation errors rather than returning incomplete state so
        ambiguous database states fail closed and never trigger unsafe deletions.
        """
        snap = _ReferenceSnapshot()

        # 1. Inspect ALL workflows across store
        runs = await self.workflow_store.list(limit=100_000, offset=0)
        for run in runs:
            item = await self.workflow_store.get(run.workflow_id)
            if item is None:
                continue
            wf_run, ctx = item
            is_locked = await self.workflow_store.has_active_lock(wf_run.workflow_id)
            is_non_terminal = wf_run.status not in TERMINAL_WORKFLOW_STATES
            keep_artifacts = (
                is_non_terminal or is_locked or (wf_run.status == WorkflowStatus.FAILED)
            )

            patch_path = ctx.shared_data.get("patch_path")
            if isinstance(patch_path, str) and patch_path.strip():
                if keep_artifacts:
                    snap.protected_patch_paths.add(self._canonical_path_str(patch_path))

            if keep_artifacts:
                if ctx.artifacts.generation_id:
                    snap.protected_generation_ids.add(ctx.artifacts.generation_id)
                if ctx.artifacts.repair_id:
                    snap.protected_repair_ids.add(ctx.artifacts.repair_id)

            ver_report = ctx.shared_data.get("verification_report")
            exec_res = getattr(ver_report, "execution_result", None)
            ws_meta = getattr(exec_res, "workspace_metadata", None)
            ws_path = getattr(ws_meta, "workspace_path", None)
            if isinstance(ws_path, str) and ws_path.strip():
                canon_ws = self._canonical_path_str(ws_path)
                if is_non_terminal or is_locked:
                    snap.active_workspace_paths.add(canon_ws)
                elif wf_run.status == WorkflowStatus.FAILED:
                    snap.debugging_workspace_paths.add(canon_ws)
                elif wf_run.status in (
                    WorkflowStatus.COMPLETED,
                    WorkflowStatus.CANCELLED,
                ):
                    snap.completed_workspace_map[canon_ws] = (
                        wf_run.workflow_id,
                        wf_run.repository_reference,
                        wf_run.last_updated_at.timestamp(),
                    )

            # Check repair attempt verification reports as well
            rep_res = ctx.shared_data.get("repair_result")
            for attempt in getattr(rep_res, "attempts", []) or []:
                att_rep = getattr(attempt, "execution_report", None)
                att_exec = getattr(att_rep, "execution_result", None)
                att_ws = getattr(att_exec, "workspace_metadata", None)
                att_ws_path = getattr(att_ws, "workspace_path", None)
                if isinstance(att_ws_path, str) and att_ws_path.strip():
                    canon_att_ws = self._canonical_path_str(att_ws_path)
                    if is_non_terminal or is_locked:
                        snap.active_workspace_paths.add(canon_att_ws)
                    elif wf_run.status == WorkflowStatus.FAILED:
                        snap.debugging_workspace_paths.add(canon_att_ws)

        # 2. Inspect governance requests (all non-rejected/non-expired/active releases)
        requests = self.governance_store.list_requests()
        active_appr_statuses = {
            ApprovalStatus.PENDING,
            ApprovalStatus.APPROVED,
            ApprovalStatus.CHANGES_REQUESTED,
            ApprovalStatus.BLOCKED,
        }
        protected_gen_ids_from_gov: set[str] = set()
        protected_rep_ids_from_gov: set[str] = set()
        protected_exec_ids_from_gov: set[str] = set()
        for req in requests:
            # Always protect generation/repair/execution artifacts bound to approvals
            if req.generation_id:
                protected_gen_ids_from_gov.add(req.generation_id)
            if req.repair_id:
                protected_rep_ids_from_gov.add(req.repair_id)
            if req.execution_id:
                protected_exec_ids_from_gov.add(req.execution_id)
            if req.artifact_binding.patch_hash:
                snap.protected_patch_hashes.add(req.artifact_binding.patch_hash.lower())
            if req.status in active_appr_statuses:
                # Re-read release records later too; keep referenced execution WS
                if req.execution_id:
                    exec_rep = self.governance_store.get_verification_report(
                        req.execution_id
                    )
                    if exec_rep and exec_rep.execution_result:
                        ws_m = exec_rep.execution_result.workspace_metadata
                        if ws_m and ws_m.workspace_path:
                            snap.active_workspace_paths.add(
                                self._canonical_path_str(ws_m.workspace_path)
                            )

        snap.protected_patch_hashes.update(
            self.governance_store.list_release_patch_hashes()
        )
        releases = self.governance_store.list_release_records()
        for rel in releases:
            try:
                appr = self.governance_store.get_request(rel.approval_id)
            except Exception:
                appr = None
            if appr is not None:
                if appr.generation_id:
                    protected_gen_ids_from_gov.add(appr.generation_id)
                if appr.repair_id:
                    protected_rep_ids_from_gov.add(appr.repair_id)
                if appr.execution_id:
                    protected_exec_ids_from_gov.add(appr.execution_id)
            if rel.status.value == "in_progress":
                if appr and appr.execution_id:
                    exec_rep = self.governance_store.get_verification_report(
                        appr.execution_id
                    )
                    if exec_rep and exec_rep.execution_result:
                        ws_m = exec_rep.execution_result.workspace_metadata
                        if ws_m and ws_m.workspace_path:
                            snap.active_workspace_paths.add(
                                self._canonical_path_str(ws_m.workspace_path)
                            )

        # 3. Protect persisted generation, repair, & execution references
        for gen in self.governance_store.list_generation_results(limit=100_000):
            if gen.patch_file_path:
                snap.protected_patch_paths.add(
                    self._canonical_path_str(gen.patch_file_path)
                )
        for gen_id in protected_gen_ids_from_gov:
            snap.protected_generation_ids.add(gen_id)

        for rep in self.governance_store.list_repair_results(limit=100_000):
            snap.protected_repair_ids.add(rep.repair_id)
            snap.protected_patch_paths.add(
                self._canonical_path_str(self.repair_dir / f"{rep.repair_id}.patch")
            )
            # Protect workspaces referenced by debugging repair history
            exec_rep = self.governance_store.get_verification_report(
                rep.initial_execution_id
            )
            if exec_rep and exec_rep.execution_result:
                ws_m = exec_rep.execution_result.workspace_metadata
                if ws_m and ws_m.workspace_path:
                    snap.debugging_workspace_paths.add(
                        self._canonical_path_str(ws_m.workspace_path)
                    )
            for att in rep.attempts:
                if att.execution_report and att.execution_report.execution_result:
                    ws_m = att.execution_report.execution_result.workspace_metadata
                    if ws_m and ws_m.workspace_path:
                        snap.debugging_workspace_paths.add(
                            self._canonical_path_str(ws_m.workspace_path)
                        )
        for rep_id in protected_rep_ids_from_gov:
            snap.protected_repair_ids.add(rep_id)
            snap.protected_patch_paths.add(
                self._canonical_path_str(self.repair_dir / f"{rep_id}.patch")
            )

        return snap

    def _quarantine_file(self, src_path: Path, category: str) -> Path:
        """Move an unreferenced or tampered file safely to quarantine."""
        target_dir = self.quarantine_dir / category
        target_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = target_dir / f"{src_path.name}.{ts}.quarantined"
        os.replace(src_path, dest)
        return dest

    def _reconcile_temp_files(
        self,
        *,
        events: list[ReconciliationEvent],
        dry_run: bool,
        now_ts: float,
    ) -> None:
        """Clean expired temporary write artifacts left by interrupted writes."""
        for label, base_dir in (
            ("generation", self.generation_dir),
            ("repair", self.repair_dir),
        ):
            if not base_dir.is_dir():
                continue
            for entry in sorted(base_dir.iterdir()):
                if not entry.is_file() or entry.is_symlink():
                    continue
                if not _TEMP_PATCH_RE.match(entry.name):
                    continue
                age = now_ts - entry.stat().st_mtime
                if age < self.temp_grace_seconds:
                    self._emit_event(
                        events,
                        resource_id=entry.name,
                        resource_type="patch_temp_file",
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.RETAINED,
                        reason=f"Fresh {label} temp write within grace window.",
                        dry_run=dry_run,
                    )
                    continue
                if dry_run:
                    self._emit_event(
                        events,
                        resource_id=entry.name,
                        resource_type="patch_temp_file",
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.WOULD_DELETE,
                        reason=f"Stale {label} temp file past grace window.",
                        dry_run=True,
                    )
                else:
                    entry.unlink(missing_ok=True)
                    self._emit_event(
                        events,
                        resource_id=entry.name,
                        resource_type="patch_temp_file",
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.DELETED,
                        reason=f"Removed stale {label} temp file past grace window.",
                        dry_run=False,
                    )

    async def _reconcile_patch_files_and_db_refs(
        self,
        snap: _ReferenceSnapshot,
        *,
        events: list[ReconciliationEvent],
        dry_run: bool,
    ) -> None:
        """Detect orphan disk patches (quarantine) and broken/corrupt DB refs."""
        # A. Check DB generation records -> missing or corrupted disk patch files
        for gen in self.governance_store.list_generation_results(limit=100_000):
            patch_path = gen.patch_file_path
            repo_ref = None
            owned = self.governance_store.get_resource_ownership(
                "generation", gen.generation_id
            )
            if owned is not None:
                repo_ref = owned[0]

            if patch_path:
                p = Path(patch_path)
                if not p.is_file():
                    self._emit_event(
                        events,
                        resource_id=gen.generation_id,
                        resource_type="generation_record",
                        path_or_ref=patch_path,
                        repository_id=repo_ref,
                        decision=ReconciliationDecision.INTEGRITY_VIOLATION,
                        reason=(
                            "Database generation record references missing patch file."
                        ),
                        dry_run=dry_run,
                        failure_detail=f"Missing file: {patch_path}",
                    )
                elif gen.patch_content:
                    expected_sha = hashlib.sha256(
                        gen.patch_content.encode("utf-8")
                    ).hexdigest()
                    actual_sha = hashlib.sha256(p.read_bytes()).hexdigest()
                    if actual_sha != expected_sha:
                        self._emit_event(
                            events,
                            resource_id=gen.generation_id,
                            resource_type="generation_patch",
                            path_or_ref=str(p),
                            repository_id=repo_ref,
                            decision=ReconciliationDecision.INTEGRITY_VIOLATION,
                            reason="Patch checksum mismatch between DB and disk.",
                            dry_run=dry_run,
                            failure_detail=(
                                f"expected={expected_sha[:12]} actual={actual_sha[:12]}"
                            ),
                        )

        # A2. Check approval/vault bindings when artifact_vault is configured
        if self.artifact_vault is not None:
            for req in self.governance_store.list_requests():
                art_id = req.artifact_binding.artifact_id
                if not art_id:
                    continue
                try:
                    art = self.artifact_vault.get_artifact(
                        repository_id=req.repository_id,
                        artifact_id=art_id,
                        expected_patch_hash=req.artifact_binding.patch_hash or None,
                    )
                    _ = art
                except (ArtifactVaultError, ArtifactMismatchError) as exc:
                    self._emit_event(
                        events,
                        resource_id=req.approval_id,
                        resource_type="approval_artifact",
                        path_or_ref=art_id,
                        repository_id=req.repository_id,
                        decision=ReconciliationDecision.INTEGRITY_VIOLATION,
                        reason=(
                            "Approval references missing or corrupted vault artifact."
                        ),
                        dry_run=dry_run,
                        failure_detail=str(exc),
                    )

        # B. Check disk patch files in generation_dir and repair_dir for orphans
        for kind, folder, known_ids in (
            ("generation_patch", self.generation_dir, snap.protected_generation_ids),
            ("repair_patch", self.repair_dir, snap.protected_repair_ids),
        ):
            if not folder.is_dir():
                continue
            for entry in sorted(folder.iterdir()):
                if not entry.is_file() or entry.is_symlink():
                    continue
                if _TEMP_PATCH_RE.match(entry.name) or entry.suffix != ".patch":
                    continue
                canon = self._canonical_path_str(entry)
                stem_id = entry.stem
                if canon in snap.protected_patch_paths or stem_id in known_ids:
                    self._emit_event(
                        events,
                        resource_id=stem_id,
                        resource_type=kind,
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.RETAINED,
                        reason="Patch artifact has active database/workflow reference.",
                        dry_run=dry_run,
                    )
                    continue

                # Check ownership table directly as an extra safety check
                res_type = "generation" if kind == "generation_patch" else "repair"
                owned = self.governance_store.get_resource_ownership(res_type, stem_id)
                if owned is not None:
                    self._emit_event(
                        events,
                        resource_id=stem_id,
                        resource_type=kind,
                        path_or_ref=str(entry),
                        repository_id=owned[0],
                        decision=ReconciliationDecision.RETAINED,
                        reason=(
                            "Patch artifact has persisted resource_ownership record."
                        ),
                        dry_run=dry_run,
                    )
                    continue

                # Protect disk patch files whose SHA-256 is still bound to an
                # approval or release record even if service history was pruned
                file_sha = hashlib.sha256(entry.read_bytes()).hexdigest().lower()
                if file_sha in snap.protected_patch_hashes:
                    self._emit_event(
                        events,
                        resource_id=stem_id,
                        resource_type=kind,
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.RETAINED,
                        reason=(
                            "Patch artifact hash is bound to an approval or release."
                        ),
                        dry_run=dry_run,
                    )
                    continue

                # Re-check immediately before quarantining (never auto-delete orphans)
                fresh_snap = await self._collect_reference_snapshot()
                if (
                    canon in fresh_snap.protected_patch_paths
                    or stem_id in fresh_snap.protected_generation_ids
                    or stem_id in fresh_snap.protected_repair_ids
                    or file_sha in fresh_snap.protected_patch_hashes
                ):
                    self._emit_event(
                        events,
                        resource_id=stem_id,
                        resource_type=kind,
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.SKIPPED_PROTECTED,
                        reason="Patch became referenced before reconciliation action.",
                        dry_run=dry_run,
                    )
                    continue

                if dry_run:
                    self._emit_event(
                        events,
                        resource_id=stem_id,
                        resource_type=kind,
                        path_or_ref=str(entry),
                        decision=ReconciliationDecision.WOULD_QUARANTINE,
                        reason=(
                            "Orphan patch file without database reference; "
                            "would quarantine (never auto-delete)."
                        ),
                        dry_run=True,
                    )
                else:
                    q_dest = self._quarantine_file(entry, kind)
                    self._emit_event(
                        events,
                        resource_id=stem_id,
                        resource_type=kind,
                        path_or_ref=str(q_dest),
                        decision=ReconciliationDecision.QUARANTINED,
                        reason=(
                            "Orphan patch file without database reference moved "
                            "to quarantine."
                        ),
                        dry_run=False,
                    )

    async def _reconcile_workspaces(
        self,
        snap: _ReferenceSnapshot,
        *,
        events: list[ReconciliationEvent],
        dry_run: bool,
        now_ts: float,
    ) -> None:
        """Apply controlled WORKSPACE_RETENTION_SECONDS only to verified safe WS."""
        ws_root = self.workspace_manager.workspace_root
        if not ws_root.is_dir():
            return
        root_resolved = ws_root.resolve()

        # Index execution_reports referencing any workspace path -> ownership map
        exec_ws_map: dict[str, tuple[str, str | None]] = {}
        for rep in self.governance_store.list_verification_reports(limit=100_000):
            if rep.execution_result and rep.execution_result.workspace_metadata:
                wp = rep.execution_result.workspace_metadata.workspace_path
                if wp:
                    owned = self.governance_store.get_resource_ownership(
                        "execution", rep.execution_id
                    )
                    repo_ref = owned[0] if owned else None
                    exec_ws_map[self._canonical_path_str(wp)] = (
                        rep.execution_id,
                        repo_ref,
                    )

        for entry in sorted(ws_root.iterdir()):
            if entry.name.startswith("."):
                continue
            if not entry.is_dir() or entry.is_symlink():
                continue
            canon = self._canonical_path_str(entry)
            if Path(canon) == root_resolved or not Path(canon).is_relative_to(
                root_resolved
            ):
                continue

            ws_id = entry.name
            if canon in snap.active_workspace_paths:
                self._emit_event(
                    events,
                    resource_id=ws_id,
                    resource_type="workspace_dir",
                    path_or_ref=canon,
                    decision=ReconciliationDecision.SKIPPED_PROTECTED,
                    reason=(
                        "Workspace belongs to active, queued, paused, or locked "
                        "workflow/approval."
                    ),
                    dry_run=dry_run,
                )
                continue

            if canon in snap.debugging_workspace_paths:
                self._emit_event(
                    events,
                    resource_id=ws_id,
                    resource_type="workspace_dir",
                    path_or_ref=canon,
                    decision=ReconciliationDecision.SKIPPED_PROTECTED,
                    reason=(
                        "Workspace preserved for failed workflow or debugging evidence."
                    ),
                    dry_run=dry_run,
                )
                continue

            completed_info = snap.completed_workspace_map.get(canon)
            exec_info = exec_ws_map.get(canon)

            if completed_info is None:
                # Uncertain ownership: e.g. execution crashed before workflow checkpoint
                # or orphaned directory without verified completed workflow state
                self._emit_event(
                    events,
                    resource_id=ws_id,
                    resource_type="workspace_dir",
                    path_or_ref=canon,
                    repository_id=exec_info[1] if exec_info else None,
                    decision=ReconciliationDecision.SKIPPED_UNCERTAIN,
                    reason=(
                        "Workspace ownership/workflow state is uncertain or "
                        "interrupted; preserved safely without deletion."
                    ),
                    dry_run=dry_run,
                )
                continue

            wf_id, repo_ref, wf_updated_ts = completed_info
            ws_mtime = max(entry.stat().st_mtime, wf_updated_ts)
            age_seconds = now_ts - ws_mtime
            if age_seconds < self.workspace_retention_seconds:
                self._emit_event(
                    events,
                    resource_id=ws_id,
                    resource_type="workspace_dir",
                    path_or_ref=canon,
                    repository_id=repo_ref,
                    workflow_id=wf_id,
                    decision=ReconciliationDecision.RETAINED,
                    reason=(
                        f"Completed workflow workspace within retention window "
                        f"({int(age_seconds)}s < {self.workspace_retention_seconds}s)."
                    ),
                    dry_run=dry_run,
                )
                continue

            # Immediate pre-deletion TOCTOU verification
            fresh_snap = await self._collect_reference_snapshot()
            if (
                canon in fresh_snap.active_workspace_paths
                or canon in fresh_snap.debugging_workspace_paths
                or await self.workflow_store.has_active_lock(wf_id)
            ):
                self._emit_event(
                    events,
                    resource_id=ws_id,
                    resource_type="workspace_dir",
                    path_or_ref=canon,
                    repository_id=repo_ref,
                    workflow_id=wf_id,
                    decision=ReconciliationDecision.SKIPPED_LOCKED,
                    reason="Workspace became locked or protected before cleanup.",
                    dry_run=dry_run,
                )
                continue

            if dry_run:
                self._emit_event(
                    events,
                    resource_id=ws_id,
                    resource_type="workspace_dir",
                    path_or_ref=canon,
                    repository_id=repo_ref,
                    workflow_id=wf_id,
                    decision=ReconciliationDecision.WOULD_DELETE,
                    reason=(
                        f"Completed workflow '{wf_id}' workspace expired past "
                        f"retention ({self.workspace_retention_seconds}s)."
                    ),
                    dry_run=True,
                )
            else:
                deleted = self.workspace_manager.cleanup(entry)
                if deleted:
                    self._emit_event(
                        events,
                        resource_id=ws_id,
                        resource_type="workspace_dir",
                        path_or_ref=canon,
                        repository_id=repo_ref,
                        workflow_id=wf_id,
                        decision=ReconciliationDecision.DELETED,
                        reason=(
                            f"Cleaned expired workspace for completed workflow "
                            f"'{wf_id}'."
                        ),
                        dry_run=False,
                    )
                else:
                    self._emit_event(
                        events,
                        resource_id=ws_id,
                        resource_type="workspace_dir",
                        path_or_ref=canon,
                        repository_id=repo_ref,
                        workflow_id=wf_id,
                        decision=ReconciliationDecision.SKIPPED_UNCERTAIN,
                        reason="Workspace cleanup did not remove target cleanly.",
                        dry_run=False,
                        failure_detail="WorkspaceManager.cleanup returned False",
                    )

    def _reconcile_docker_volumes(
        self,
        *,
        events: list[ReconciliationEvent],
        dry_run: bool,
        docker_volume_lister: Callable[[], list[str]] | None = None,
        docker_active_volumes_fn: Callable[[], set[str]] | None = None,
        docker_volume_remover: Callable[[str], bool] | None = None,
    ) -> None:
        """Inspect and clean only orphaned per-execution agentforge-ws volumes."""
        if docker_volume_lister is None:
            docker_bin = shutil.which("docker")
            if not docker_bin:
                return
            try:
                ls_proc = subprocess.run(  # noqa: S603  # nosec B603
                    [docker_bin, "volume", "ls", "--format", "{{.Name}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if ls_proc.returncode != 0:
                    return
                candidate_vols = [
                    line.strip()
                    for line in ls_proc.stdout.splitlines()
                    if _PER_EXEC_VOLUME_RE.match(line.strip())
                ]
                ps_proc = subprocess.run(  # noqa: S603  # nosec B603
                    [docker_bin, "ps", "-a", "--format", "{{.Mounts}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                mounted_text = ps_proc.stdout if ps_proc.returncode == 0 else ""
                active_vols = {v for v in candidate_vols if v in mounted_text}
            except Exception as exc:
                logger.debug("Skipping Docker volume reconciliation probe: %s", exc)
                return

            def _default_remove(vol_name: str) -> bool:
                rm_proc = subprocess.run(  # noqa: S603  # nosec B603
                    [docker_bin, "volume", "rm", vol_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                return rm_proc.returncode == 0

            remover = docker_volume_remover or _default_remove
        else:
            candidate_vols = [
                v.strip()
                for v in docker_volume_lister()
                if _PER_EXEC_VOLUME_RE.match(v.strip())
            ]
            active_vols = (
                docker_active_volumes_fn() if docker_active_volumes_fn else set()
            )
            if docker_volume_remover is None:
                return
            remover = docker_volume_remover

        for vol in sorted(candidate_vols):
            if vol in active_vols:
                self._emit_event(
                    events,
                    resource_id=vol,
                    resource_type="docker_volume",
                    path_or_ref=vol,
                    decision=ReconciliationDecision.SKIPPED_PROTECTED,
                    reason=(
                        "Per-execution Docker volume is currently attached "
                        "to a container."
                    ),
                    dry_run=dry_run,
                )
                continue
            if dry_run:
                self._emit_event(
                    events,
                    resource_id=vol,
                    resource_type="docker_volume",
                    path_or_ref=vol,
                    decision=ReconciliationDecision.WOULD_DELETE,
                    reason="Orphaned per-execution Docker volume eligible for removal.",
                    dry_run=True,
                )
            elif remover(vol):
                self._emit_event(
                    events,
                    resource_id=vol,
                    resource_type="docker_volume",
                    path_or_ref=vol,
                    decision=ReconciliationDecision.DELETED,
                    reason="Removed orphaned per-execution Docker volume.",
                    dry_run=False,
                )

    async def reconcile(
        self,
        *,
        dry_run: bool = True,
        now_ts: float | None = None,
        clean_docker_volumes: bool = False,
        docker_volume_lister: Callable[[], list[str]] | None = None,
        docker_active_volumes_fn: Callable[[], set[str]] | None = None,
        docker_volume_remover: Callable[[str], bool] | None = None,
    ) -> ReconciliationSummary:
        """Run a full fail-closed artifact and workspace reconciliation cycle."""
        started = datetime.now(UTC).isoformat()
        effective_now = now_ts if now_ts is not None else time.time()
        events: list[ReconciliationEvent] = []
        lease = FileLeaseLock(self.lease_path, ttl_seconds=self.lease_ttl_seconds)
        lease.acquire()
        try:
            snap = await self._collect_reference_snapshot()
            self._reconcile_temp_files(
                events=events, dry_run=dry_run, now_ts=effective_now
            )
            await self._reconcile_patch_files_and_db_refs(
                snap, events=events, dry_run=dry_run
            )
            await self._reconcile_workspaces(
                snap, events=events, dry_run=dry_run, now_ts=effective_now
            )
            if clean_docker_volumes:
                self._reconcile_docker_volumes(
                    events=events,
                    dry_run=dry_run,
                    docker_volume_lister=docker_volume_lister,
                    docker_active_volumes_fn=docker_active_volumes_fn,
                    docker_volume_remover=docker_volume_remover,
                )
        finally:
            lease.release()

        counts: dict[str, int] = {}
        for ev in events:
            key = ev.decision.value
            counts[key] = counts.get(key, 0) + 1

        return ReconciliationSummary(
            dry_run=dry_run,
            started_at=started,
            completed_at=datetime.now(UTC).isoformat(),
            events=events,
            counts=counts,
        )
