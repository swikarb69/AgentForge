"""Unit tests for non-destructive live Docker volume & Postgres DR snapshots."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import RepositoryPermission, UserIdentity
from backend.app.approval.identity_store import SqliteIdentityStore
from backend.app.approval.models import ApprovalRole, ArtifactBinding, DecisionOutcome
from backend.app.approval.service import ApprovalService
from backend.app.core.backup_automation import (
    EXIT_VALIDATION_ERROR,
    BackupAutomationError,
)
from backend.app.core.docker_snapshot import (
    collect_non_secret_config_paths,
    run_live_docker_backup,
    snapshot_container_postgres,
    snapshot_container_sqlite,
)
from backend.app.core.dr_backup import (
    restore_encrypted_backup_bundle,
    verify_encrypted_backup_bundle,
)


def _create_wal_populated_sqlite(db_path: Path) -> tuple[str, str]:
    """Create a WAL-mode SQLite DB with uncommitted-to-mainframe WAL data."""
    gov = SqliteGovernanceStore(db_path=db_path)
    vault = SqliteArtifactVault(db_path=db_path)
    identity = SqliteIdentityStore(db_path=db_path)

    admin = UserIdentity(
        actor_id="https://sso.example.com/realms/agentforge#admin-1",
        username="admin",
        display_name="Admin",
        roles=[ApprovalRole.ADMIN],
        auth_provider="oidc",
    )
    eng = UserIdentity(
        actor_id="https://sso.example.com/realms/agentforge#eng-1",
        username="eng",
        display_name="Engineer",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"org/repo": ["read", "write"]},
        auth_provider="oidc",
    )
    approver = UserIdentity(
        actor_id="https://sso.example.com/realms/agentforge#app-1",
        username="approver",
        display_name="Approver",
        roles=[ApprovalRole.APPROVER],
        repository_permissions={"org/repo": ["read", "approve"]},
        auth_provider="oidc",
    )
    identity.ensure_user(
        actor_id=admin.actor_id,
        username="admin",
        display_name="Admin",
        roles=[ApprovalRole.ADMIN],
    )
    identity.ensure_user(
        actor_id=eng.actor_id,
        username="eng",
        display_name="Engineer",
        roles=[ApprovalRole.REQUESTER],
    )
    identity.grant_repository_permission(
        authorizing_actor=admin,
        target_actor_id=eng.actor_id,
        repository_id="org/repo",
        permission=RepositoryPermission.WRITE.value,
    )

    patch_text = "--- a/mod.py\n+++ b/mod.py\n@@ -1 +1 @@\n-a\n+b\n"
    stored = vault.store_patch_artifact(
        repository_id="org/repo",
        candidate_id="cand-wal-1",
        patch_content=patch_text,
        owner_id=eng.actor_id,
    )
    svc = ApprovalService(artifact_vault=vault, governance_store=gov)
    req = svc.create_approval_request(
        actor=eng,
        repository_id="org/repo",
        release_candidate_id="cand-wal-1",
        artifact_binding=ArtifactBinding(
            artifact_id=stored.artifact_id,
            patch_hash=stored.patch_sha256,
            artifact_version=stored.artifact_version,
        ),
    )
    svc.submit_decision(
        actor=approver,
        approval_id=req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="WAL snapshot check",
        current_patch_hash=stored.patch_sha256,
    )

    # Leave uncheckpointed WAL pages via journal_mode=WAL before snapshot
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.commit()
    conn.close()
    return req.approval_id, stored.patch_sha256


def test_live_docker_backup_captures_wal_artifacts_workspaces_pg_and_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full live-Docker DR snapshot, secret exclusion, and isolated restore."""
    live_sim = tmp_path / "sim_container"
    live_sim.mkdir()
    sim_db = live_sim / "agentforge.db"
    approval_id, expected_patch_hash = _create_wal_populated_sqlite(sim_db)

    sim_artifacts = live_sim / "artifacts" / "generation"
    sim_artifacts.mkdir(parents=True)
    (sim_artifacts / "GEN-WAL1.patch").write_text(
        "--- a/x.py\n+++ b/x.py\n", encoding="utf-8"
    )
    sim_workspaces = live_sim / "workspaces" / "repo-1"
    sim_workspaces.mkdir(parents=True)
    (sim_workspaces / "app.py").write_text("print('ok')\n", encoding="utf-8")

    fake_repo = tmp_path / "repo"
    (fake_repo / "deploy" / "keycloak").mkdir(parents=True)
    (fake_repo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (fake_repo / "docker-compose.prod.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    (fake_repo / "deploy" / "keycloak" / "agentforge-realm.json").write_text(
        '{"realm":"agentforge"}', encoding="utf-8"
    )
    # Secrets in repo must NEVER be gathered
    (fake_repo / ".env").write_text(
        "GEMINI_API_KEY=secret-should-never-enter", encoding="utf-8"
    )

    key_material = "Live-Docker-Key-Material-32Chars!!"  # noqa: S105
    key_file = tmp_path / "backup.key"
    key_file.write_text(key_material, encoding="utf-8")
    backup_dir = tmp_path / "F_AgentForgeBackups"

    recorded_cmds: list[list[str]] = []

    def _fake_which(name: str) -> str:
        assert name == "docker"
        return "docker"

    def _fake_run(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[Any]:
        recorded_cmds.append(list(cmd))
        # Ensure destructive docker commands are never invoked
        assert not any(bad in cmd for bad in ("rm", "down", "prune", "restart", "stop"))

        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, stdout="27.0.0\n", stderr="")

        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")

        if cmd[1] == "exec" and "python" in cmd:
            snap_tmp = tmp_path / "wal_online_snap.db"
            src = sqlite3.connect(str(sim_db))
            dst = sqlite3.connect(str(snap_tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            raw = snap_tmp.read_bytes()
            snap_tmp.unlink()
            return subprocess.CompletedProcess(cmd, 0, stdout=raw, stderr=b"")

        if cmd[1] == "cp" and "/app/agentforge-artifacts/." in cmd[2]:
            dest = Path(cmd[3])
            shutil.copytree(live_sim / "artifacts", dest, dirs_exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if cmd[1] == "cp" and "/app/agentforge-workspaces/." in cmd[2]:
            dest = Path(cmd[3])
            shutil.copytree(live_sim / "workspaces", dest, dirs_exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if cmd[1] == "exec" and "pg_dump" in " ".join(cmd):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b"PGDMP\x01\x0e\x00SYNTHETIC_KC", stderr=b""
            )

        raise AssertionError(f"Unexpected docker command: {cmd}")

    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    cfg_paths = collect_non_secret_config_paths(fake_repo)
    assert all(p.name != ".env" for p in cfg_paths)

    res = run_live_docker_backup(
        repo_root=fake_repo,
        key_file=key_file,
        backup_dir=backup_dir,
        min_free_bytes=1024,
    )
    bundle_path = Path(res["bundle_file"])
    assert res["verified"] is True
    assert bundle_path.exists()
    assert res["component_counts"] == {
        "sqlite_db": 1,
        "artifacts": 1,
        "workspaces": 1,
        "keycloak_pg_dump": 1,
        "config": 3,
    }
    assert res["snapshot_sources"]["plaintext_staging_cleaned"] is True
    assert b"WAL snapshot check" not in bundle_path.read_bytes()
    assert key_material not in bundle_path.read_text(
        encoding="latin-1", errors="ignore"
    )

    verify = verify_encrypted_backup_bundle(bundle_path, key_file=key_file)
    assert verify["verified"] is True

    # Wrong passphrase fails closed
    wrong_key = tmp_path / "wrong.key"
    wrong_key.write_text("Wrong-Key-Material-32Chars-Fail!!", encoding="utf-8")
    with pytest.raises(ValueError, match="Bundle decryption failed"):
        verify_encrypted_backup_bundle(bundle_path, key_file=wrong_key)

    # Full isolated restore rehearsal
    restore_root = tmp_path / "isolated_restore"
    restored = restore_encrypted_backup_bundle(
        bundle_path=bundle_path,
        target_db=restore_root / "restored.db",
        target_artifacts_dir=restore_root / "artifacts",
        target_workspaces_dir=restore_root / "workspaces",
        target_keycloak_dump=restore_root / "kc.pgdump",
        target_config_dir=restore_root / "config",
        key_file=key_file,
    )
    assert restored["restored"] is True
    assert restored["db_result"]["post_restore_integrity"] == "ok"
    assert restored["artifacts_restored"] == 1
    assert restored["workspaces_restored"] == 1
    assert restored["keycloak_dump_restored"] is True
    assert restored["configs_restored"] == 3
    assert (restore_root / "kc.pgdump").read_bytes().startswith(b"PGDMP")

    restored_gov = SqliteGovernanceStore(db_path=restore_root / "restored.db")
    restored_vault = SqliteArtifactVault(db_path=restore_root / "restored.db")
    restored_svc = ApprovalService(
        artifact_vault=restored_vault, governance_store=restored_gov
    )
    ok_chain, chain_errors = restored_svc.verify_audit_integrity(approval_id)
    assert ok_chain is True
    assert chain_errors == []
    stored_req = restored_gov.get_request(approval_id)
    assert stored_req is not None
    assert stored_req.artifact_binding.patch_hash == expected_patch_hash


def test_docker_snapshot_rejects_invalid_names_and_bad_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify container validation and fail-closed snapshot header checks."""
    with pytest.raises(BackupAutomationError) as bad_name:
        snapshot_container_sqlite(
            container="bad;rm -rf /",
            container_db_path="/app/agentforge.db",
            dest_db=tmp_path / "out.db",
            docker_bin="docker",
        )
    assert bad_name.value.exit_code == EXIT_VALIDATION_ERROR

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, stdout=b"NOT_PGDMP", stderr=b""
        ),
    )
    with pytest.raises(BackupAutomationError, match="PGDMP"):
        snapshot_container_postgres(
            container="agentforge-kc-postgres-iso",
            dest_dump=tmp_path / "kc.pgdump",
            docker_bin="docker",
        )
