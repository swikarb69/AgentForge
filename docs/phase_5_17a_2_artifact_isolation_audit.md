# Phase 5.17A.2 — Artifact & Workspace Isolation Audit

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Components:** `Settings.GENERATION_ARTIFACT_DIR`, `Settings.REPAIR_ARTIFACT_DIR`, `PatchBuilder` ([`patch.py`](../backend/app/generation/patch.py)), orchestration adapters ([`adapters.py`](../backend/app/orchestration/adapters.py)), [`LifecycleReconciler`](../backend/app/core/lifecycle_reconciler.py), and [`WorkspaceManager`](../backend/app/execution/workspace.py).

---

## 1. Audit Findings & Remediations

1. **MEDIUM-HIGH — Import-Time Default Freeze in `PatchBuilder.__init__`:**
   - *Before Fix:* `def __init__(self, artifact_dir: str = settings.GENERATION_ARTIFACT_DIR)` bound `"agentforge-artifacts/generation"` once at module import time, ignoring runtime `settings.GENERATION_ARTIFACT_DIR` overrides or test `monkeypatch` updates.
   - *Fix in [`patch.py`](../backend/app/generation/patch.py):* Changed default to `None` and resolved `settings.GENERATION_ARTIFACT_DIR` dynamically inside `__init__`.
2. **MEDIUM — Artifact Identifier Traversal & Symlink Checks:**
   - *Fix in [`patch.py`](../backend/app/generation/patch.py) & [`adapters.py`](../backend/app/orchestration/adapters.py):* Added single-segment ID validation (`".."`, `/`, `\`, `:`, `\x00` rejected) plus symlink rejection and `.resolve().is_relative_to(root_resolved)` checks in `PatchBuilder.save_artifact()`, `_safe_artifact_file_path()`, and `_write_patch_atomically()`.
3. **MEDIUM — Eliminated Cross-Environment Fallback in `_resolve_active_patch`:**
   - *Before Fix:* Even when `GENERATION_ARTIFACT_DIR` or `REPAIR_ARTIFACT_DIR` was overridden to an isolated temp path, `_resolve_active_patch()` still probed cwd `agentforge-artifacts/generation/` and `agentforge-artifacts/repair/`.
   - *Fix in [`adapters.py`](../backend/app/orchestration/adapters.py):* Restricted disk fallback strictly to `[repair_root / ...]` and `[gen_root / ...]`. When unconfigured, `REPAIR_ARTIFACT_DIR` and `GENERATION_ARTIFACT_DIR` default identically to `"agentforge-artifacts/repair"` and `"agentforge-artifacts/generation"`, preserving legacy recovery while preventing cross-contamination during isolated runs.

---

## 2. Backward Compatibility, Cleanup Containment & Integrity

- **Legacy Defaults Unchanged:** `GENERATION_ARTIFACT_DIR="agentforge-artifacts/generation"` and `REPAIR_ARTIFACT_DIR="agentforge-artifacts/repair"` remain unchanged when unset.
- **Zero Cross-Directory Contamination:** Generation artifacts write strictly under `GENERATION_ARTIFACT_DIR`; adapter-saved repair patches write strictly under `REPAIR_ARTIFACT_DIR`; `_resolve_active_patch()` checks repair storage solely inside `REPAIR_ARTIFACT_DIR` and generation storage solely inside `GENERATION_ARTIFACT_DIR`.
- **Lifecycle Cleanup Containment (`LifecycleReconciler`):** Non-recursive `.iterdir()` inside `generation_dir`/`repair_dir` skips symlinks, moves unreferenced orphans solely to `quarantine_dir`, refuses deleting files outside owned roots, enforces `WORKSPACE_ROOT` containment (`WorkspaceManager.validate_workspace_path`), and preserves `WORKSPACE_RETENTION_SECONDS` and `INTEGRITY_VIOLATION` detection (`20/20` chaos tests passed).
- **SHA-256 Binding & Vault Integrity:** `SqliteArtifactVault` immutable triggers and exact UTF-8 `patch_bytes` / `patch_sha256` verification in `ControlledReleaseService` and `ReleaseReadinessEngine` remain intact.
