"""Phase 5.19 backup automation, error handling & isolated restore drill tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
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
    EXIT_DISK_SPACE_ERROR,
    EXIT_LOCK_CONFLICT,
    EXIT_VALIDATION_ERROR,
    EXIT_VERIFICATION_ERROR,
    BackupAutomationError,
    _exclusive_backup_lock,
    run_automated_backup,
)
from backend.app.core.dr_backup import (
    restore_encrypted_backup_bundle,
    verify_encrypted_backup_bundle,
)


def test_automated_backup_is_additive_and_never_exposes_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify additive timestamps, collision protection, and zero key leaks."""
    src_db = tmp_path / "app.db"
    SqliteGovernanceStore(db_path=src_db)
    arts = tmp_path / "artifacts"
    arts.mkdir()
    (arts / "patch1.patch").write_text("diff --git a/x b/x\n", encoding="utf-8")

    key_material = "Test-Backup-Key-Material-2026-Unit!"  # noqa: S105
    key_file = tmp_path / "backup.key"
    key_file.write_text(key_material, encoding="utf-8")
    backup_dir = tmp_path / "backups"

    monkeypatch.setenv("AGENTFORGE_DR_KEY_FILE", str(key_file))
    res1 = run_automated_backup(
        source_db=src_db,
        backup_dir=backup_dir,
        artifacts_dir=arts,
        min_free_bytes=1024,
    )
    bundle1 = Path(res1["bundle_file"])
    assert res1["verified"] is True
    assert bundle1.exists()

    # Second automated backup creates a brand-new file and preserves first backup intact
    res2 = run_automated_backup(
        source_db=src_db,
        backup_dir=backup_dir,
        artifacts_dir=arts,
        key_file=key_file,
        min_free_bytes=1024,
    )
    bundle2 = Path(res2["bundle_file"])
    assert bundle2 != bundle1
    assert bundle1.exists()
    assert bundle2.exists()

    # Explicit collision must fail closed without overwriting bundle1
    with pytest.raises(BackupAutomationError) as exc_info:
        run_automated_backup(
            source_db=src_db,
            backup_dir=backup_dir,
            key_file=key_file,
            output_bundle=bundle1,
            min_free_bytes=1024,
        )
    assert exc_info.value.exit_code == EXIT_VALIDATION_ERROR

    # Secret material must never appear in history logs or sidecar metadata
    history_text = (backup_dir / "backup-history.jsonl").read_text(encoding="utf-8")
    meta_text = Path(f"{bundle1}.meta.json").read_text(encoding="utf-8")
    assert key_material not in history_text
    assert key_material not in meta_text


def test_automated_backup_handles_lock_disk_corruption_and_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify lock conflict, disk shortage, truncated/corrupted archive, & bad key."""
    src_db = tmp_path / "app.db"
    SqliteGovernanceStore(db_path=src_db)
    key_file = tmp_path / "backup.key"
    key_file.write_text("Valid-Key-Material-At-Least-16-Chars", encoding="utf-8")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    # 1. Missing source DB -> exit code 2
    with pytest.raises(BackupAutomationError) as missing_exc:
        run_automated_backup(
            source_db=tmp_path / "nonexistent.db",
            backup_dir=backup_dir,
            key_file=key_file,
            min_free_bytes=1024,
        )
    assert missing_exc.value.exit_code == EXIT_VALIDATION_ERROR

    # 2. Insufficient disk space -> exit code 4
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: shutil._ntuple_diskusage(10_000, 9_500, 500),
    )
    with pytest.raises(BackupAutomationError) as disk_exc:
        run_automated_backup(
            source_db=src_db,
            backup_dir=backup_dir,
            key_file=key_file,
            min_free_bytes=1_000_000,
        )
    assert disk_exc.value.exit_code == EXIT_DISK_SPACE_ERROR
    monkeypatch.undo()

    # 3. Overlapping active lock -> exit code 3
    lock_file = backup_dir / ".agentforge-backup.lock"
    with _exclusive_backup_lock(lock_file):
        with pytest.raises(BackupAutomationError) as lock_exc:
            run_automated_backup(
                source_db=src_db,
                backup_dir=backup_dir,
                key_file=key_file,
                min_free_bytes=1024,
            )
        assert lock_exc.value.exit_code == EXIT_LOCK_CONFLICT

    # 4. Stale lock (dead PID + expired lease) recovers safely
    lock_file.write_text(
        json.dumps({"owner_id": "dead", "pid": 99999999, "expires_at": 1.0}),
        encoding="utf-8",
    )
    res = run_automated_backup(
        source_db=src_db,
        backup_dir=backup_dir,
        key_file=key_file,
        min_free_bytes=1024,
    )
    bundle = Path(res["bundle_file"])
    assert res["verified"] is True

    # 5. Truncated archive fails closed
    trunc_bundle = tmp_path / "truncated.afbak"
    trunc_bundle.write_bytes(bundle.read_bytes()[:20])
    with pytest.raises(ValueError, match="Invalid encrypted backup bundle header"):
        verify_encrypted_backup_bundle(trunc_bundle, key_file=key_file)

    # 6. Corrupted archive with wrong key fails closed
    bad_key = tmp_path / "bad.key"
    bad_key.write_text("Wrong-Passphrase-Material-9999999", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid key or tampered ciphertext"):
        verify_encrypted_backup_bundle(bundle, key_file=bad_key)

    # 7. Simulated post-backup verification failure returns EXIT_VERIFICATION_ERROR
    monkeypatch.setattr(
        "backend.app.core.backup_automation.verify_encrypted_backup_bundle",
        lambda *_a, **_kw: {"verified": False},
    )
    with pytest.raises(BackupAutomationError) as ver_exc:
        run_automated_backup(
            source_db=src_db,
            backup_dir=backup_dir,
            key_file=key_file,
            min_free_bytes=1024,
        )
    assert ver_exc.value.exit_code == EXIT_VERIFICATION_ERROR


def test_phase5_19_isolated_restore_rehearsal_and_cli_exit_codes(
    tmp_path: Path,
) -> None:
    """Full Stage 3 isolated restore rehearsal + CLI error exit codes."""
    live_dir = tmp_path / "isolated_live"
    live_db = live_dir / "agentforge.db"
    live_arts = live_dir / "artifacts"
    live_arts.mkdir(parents=True)
    key_file = tmp_path / "rehearsal.key"
    key_file.write_text("Stage3-Isolated-Drill-Key-2026!!", encoding="utf-8")

    gov = SqliteGovernanceStore(db_path=live_db)
    vault = SqliteArtifactVault(db_path=live_db)
    ident = SqliteIdentityStore(db_path=live_db)

    admin = UserIdentity(
        actor_id="https://127.0.0.1:18445/realms/agentforge#admin1",
        username="admin1",
        display_name="Admin One",
        roles=[ApprovalRole.ADMIN],
        auth_provider="oidc",
    )
    eng = UserIdentity(
        actor_id="https://127.0.0.1:18445/realms/agentforge#eng1",
        username="eng1",
        display_name="Engineer One",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"org/repo": ["read", "write"]},
        auth_provider="oidc",
    )
    rev = UserIdentity(
        actor_id="https://127.0.0.1:18445/realms/agentforge#rev1",
        username="rev1",
        display_name="Reviewer One",
        roles=[ApprovalRole.APPROVER],
        repository_permissions={"org/repo": ["read", "approve"]},
        auth_provider="oidc",
    )
    ident.ensure_user(
        actor_id=admin.actor_id,
        username="admin1",
        display_name="Admin One",
        roles=[ApprovalRole.ADMIN],
    )
    ident.ensure_user(
        actor_id=eng.actor_id,
        username="eng1",
        display_name="Engineer One",
        roles=[ApprovalRole.REQUESTER],
    )
    ident.grant_repository_permission(
        authorizing_actor=admin,
        target_actor_id=eng.actor_id,
        repository_id="org/repo",
        permission=RepositoryPermission.WRITE.value,
    )
    patch = "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-pass\n+return True\n"
    (live_arts / "rehearsal.patch").write_text(patch, encoding="utf-8")
    stored = vault.store_patch_artifact(
        repository_id="org/repo",
        candidate_id="cand-rehearsal",
        patch_content=patch,
        owner_id=eng.actor_id,
    )
    svc = ApprovalService(artifact_vault=vault, governance_store=gov)
    req = svc.create_approval_request(
        actor=eng,
        repository_id="org/repo",
        release_candidate_id="cand-rehearsal",
        artifact_binding=ArtifactBinding(
            artifact_id=stored.artifact_id,
            patch_hash=stored.patch_sha256,
            artifact_version=stored.artifact_version,
        ),
    )
    svc.submit_decision(
        actor=rev,
        approval_id=req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="Stage 3 rehearsal approval",
        current_patch_hash=stored.patch_sha256,
    )

    backup_dir = tmp_path / "rehearsal_backups"
    cli_ok = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "scripts/backup_automation.py",
            "--source-db",
            str(live_db),
            "--backup-dir",
            str(backup_dir),
            "--artifacts-dir",
            str(live_arts),
            "--key-file",
            str(key_file),
            "--min-free-bytes",
            "1024",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_payload: dict[str, Any] = json.loads(cli_ok.stdout)
    assert cli_payload["verified"] is True

    # CLI fails cleanly with non-zero code on missing DB
    env_clean = dict(os.environ)
    cli_fail = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "scripts/backup_automation.py",
            "--source-db",
            str(tmp_path / "nope.db"),
            "--backup-dir",
            str(backup_dir),
            "--key-file",
            str(key_file),
        ],
        capture_output=True,
        text=True,
        env=env_clean,
    )
    assert cli_fail.returncode == EXIT_VALIDATION_ERROR

    # Restore rehearsal strictly into isolated recovery dir
    rec_dir = tmp_path / f"isolated_restore_{int(time.time())}"
    rec_db = rec_dir / "restored.db"
    rec_arts = rec_dir / "artifacts"
    restore_res = restore_encrypted_backup_bundle(
        bundle_path=Path(cli_payload["bundle_file"]),
        target_db=rec_db,
        target_artifacts_dir=rec_arts,
        key_file=key_file,
    )
    assert restore_res["db_result"]["post_restore_integrity"] == "ok"
    assert restore_res["db_result"]["table_counts"]["approval_requests"] >= 1
    assert restore_res["db_result"]["table_counts"]["schema_migrations"] >= 1
    assert (rec_arts / "rehearsal.patch").read_text(encoding="utf-8") == patch

    rec_gov = SqliteGovernanceStore(db_path=rec_db)
    rec_vault = SqliteArtifactVault(db_path=rec_db)
    rec_svc = ApprovalService(artifact_vault=rec_vault, governance_store=rec_gov)
    ok_audit, audit_errs = rec_svc.verify_audit_integrity(req.approval_id)
    assert ok_audit is True and audit_errs == []
