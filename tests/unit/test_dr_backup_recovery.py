"""Isolated DR drill & regression tests for coordinated encrypted backups."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import RepositoryPermission, UserIdentity
from backend.app.approval.identity_store import SqliteIdentityStore
from backend.app.approval.models import (
    ApprovalRole,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.service import ApprovalService
from backend.app.core.dr_backup import (
    _validate_archive_member_path,
    create_encrypted_backup_bundle,
    restore_encrypted_backup_bundle,
    verify_encrypted_backup_bundle,
)


def _make_identity(
    subject: str,
    *,
    role: ApprovalRole,
    repo_perms: dict[str, list[str]] | None = None,
) -> UserIdentity:
    issuer = "https://sso.example.com/realms/agentforge"
    return UserIdentity(
        actor_id=f"{issuer}#{subject}",
        username=subject,
        display_name=subject.title(),
        roles=[role],
        repository_permissions=repo_perms or {},
        auth_provider="oidc",
    )


def test_encrypted_dr_backup_full_recovery_drill(tmp_path: Path) -> None:
    """Full DR drill: DB + .patch artifact + ACLs + audit chain recover intact."""
    live_root = tmp_path / "live"
    live_db = live_root / "agentforge.db"
    live_artifacts = live_root / "artifacts"
    live_artifacts.mkdir(parents=True, exist_ok=True)
    live_workspaces = live_root / "workspaces"
    ws_readme = live_workspaces / "repo-a" / "README.md"
    ws_readme.parent.mkdir(parents=True, exist_ok=True)
    ws_readme.write_text("ws state\n", encoding="utf-8")

    live_kc_dump = tmp_path / "keycloak.pgdump"
    live_kc_dump.write_bytes(b"PGDMP_SYNTHETIC_KEYCLOAK_STATE")

    safe_cfg_dir = tmp_path / "deploy_cfg"
    safe_cfg_dir.mkdir()
    (safe_cfg_dir / "agentforge-realm.json").write_text(
        '{"realm":"agentforge"}', encoding="utf-8"
    )

    key_file = tmp_path / "backup.key"
    key_file.write_text("correct-horse-battery-staple-32chars!", encoding="utf-8")

    gov = SqliteGovernanceStore(db_path=live_db)
    vault = SqliteArtifactVault(db_path=live_db)
    identity = SqliteIdentityStore(db_path=live_db)

    admin_actor = _make_identity("alice-admin", role=ApprovalRole.ADMIN)
    eng_actor = _make_identity(
        "bob-eng",
        role=ApprovalRole.REQUESTER,
        repo_perms={"octocat/agentforge": ["read", "write"]},
    )
    rev_actor = _make_identity(
        "carol-rev",
        role=ApprovalRole.APPROVER,
        repo_perms={"octocat/agentforge": ["read", "approve"]},
    )
    identity.ensure_user(
        actor_id=admin_actor.actor_id,
        username="alice-admin",
        display_name="Alice Admin",
        roles=[ApprovalRole.ADMIN],
    )
    identity.ensure_user(
        actor_id=eng_actor.actor_id,
        username="bob-eng",
        display_name="Bob Eng",
        roles=[ApprovalRole.REQUESTER],
    )
    identity.grant_repository_permission(
        authorizing_actor=admin_actor,
        target_actor_id=eng_actor.actor_id,
        repository_id="octocat/agentforge",
        permission=RepositoryPermission.WRITE.value,
    )

    patch_text = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
    patch_file = live_artifacts / "req-1.patch"
    patch_file.write_text(patch_text, encoding="utf-8")

    stored = vault.store_patch_artifact(
        repository_id="octocat/agentforge",
        candidate_id="cand-dr-1",
        patch_content=patch_text,
        owner_id=eng_actor.actor_id,
    )
    binding = ArtifactBinding(
        artifact_id=stored.artifact_id,
        patch_hash=stored.patch_sha256,
        artifact_version=stored.artifact_version,
    )
    svc = ApprovalService(artifact_vault=vault, governance_store=gov)
    req = svc.create_approval_request(
        actor=eng_actor,
        repository_id="octocat/agentforge",
        release_candidate_id="cand-dr-1",
        artifact_binding=binding,
    )
    svc.submit_decision(
        actor=rev_actor,
        approval_id=req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="DR drill approval",
        current_patch_hash=stored.patch_sha256,
    )
    pre_ok, pre_errors = svc.verify_audit_integrity(req.approval_id)
    assert pre_ok is True
    assert pre_errors == []

    bundle_path = tmp_path / "offsite" / "agentforge-dr-test.afbak"
    backup_summary = create_encrypted_backup_bundle(
        source_db=live_db,
        output_bundle=bundle_path,
        artifacts_dir=live_artifacts,
        workspaces_dir=live_workspaces,
        keycloak_dump_file=live_kc_dump,
        config_paths=[safe_cfg_dir / "agentforge-realm.json"],
        key_file=key_file,
    )
    assert backup_summary["component_counts"] == {
        "sqlite_db": 1,
        "artifacts": 1,
        "workspaces": 1,
        "keycloak_pg_dump": 1,
        "config": 1,
    }
    assert bundle_path.exists()
    assert Path(f"{bundle_path}.meta.json").exists()
    assert b"DR drill approval" not in bundle_path.read_bytes()

    verify_summary = verify_encrypted_backup_bundle(bundle_path, key_file=key_file)
    assert verify_summary["verified"] is True

    dr_root = tmp_path / "recovery"
    dr_db = dr_root / "agentforge.db"
    dr_artifacts = dr_root / "artifacts"
    dr_workspaces = dr_root / "workspaces"
    dr_kc_dump = dr_root / "keycloak.pgdump"
    dr_cfg_dir = dr_root / "config"

    restore_summary = restore_encrypted_backup_bundle(
        bundle_path=bundle_path,
        target_db=dr_db,
        target_artifacts_dir=dr_artifacts,
        target_workspaces_dir=dr_workspaces,
        target_keycloak_dump=dr_kc_dump,
        target_config_dir=dr_cfg_dir,
        key_file=key_file,
    )
    assert restore_summary["restored"] is True
    assert restore_summary["db_result"]["post_restore_integrity"] == "ok"
    assert restore_summary["artifacts_restored"] == 1
    assert restore_summary["workspaces_restored"] == 1
    assert restore_summary["keycloak_dump_restored"] is True
    assert restore_summary["configs_restored"] == 1

    restored_gov = SqliteGovernanceStore(db_path=dr_db)
    restored_vault = SqliteArtifactVault(db_path=dr_db)
    restored_identity = SqliteIdentityStore(db_path=dr_db)
    restored_svc = ApprovalService(
        artifact_vault=restored_vault, governance_store=restored_gov
    )

    restored_req = restored_svc.get_approval_request(req.approval_id, actor=eng_actor)
    assert restored_req.artifact_binding.patch_hash == stored.patch_sha256
    restored_art = restored_svc.get_request_artifact(req.approval_id, actor=eng_actor)
    assert restored_art.patch_content == patch_text
    assert (dr_artifacts / "req-1.patch").read_text(encoding="utf-8") == patch_text

    post_ok, post_errors = restored_svc.verify_audit_integrity(req.approval_id)
    assert post_ok is True
    assert post_errors == []

    restored_user = restored_identity.get_user(eng_actor.actor_id)
    assert restored_user is not None
    assert "write" in restored_user.repository_permissions.get("octocat/agentforge", [])
    assert dr_kc_dump.read_bytes() == b"PGDMP_SYNTHETIC_KEYCLOAK_STATE"
    assert (dr_cfg_dir / "agentforge-realm.json").exists()


def test_encrypted_dr_backup_rejects_wrong_key_tamper_and_secrets(
    tmp_path: Path,
) -> None:
    """Fail-closed on wrong key, ciphertext tampering, or secret inclusion."""
    src_db = tmp_path / "src.db"
    SqliteGovernanceStore(db_path=src_db)
    key_file = tmp_path / "key.txt"
    key_file.write_text("strong-passphrase-material-12345", encoding="utf-8")

    bad_env = tmp_path / ".env"
    bad_env.write_text("SECRET_KEY=do-not-bundle\n", encoding="utf-8")
    with pytest.raises(ValueError, match="secret-bearing config"):
        create_encrypted_backup_bundle(
            source_db=src_db,
            output_bundle=tmp_path / "bad.afbak",
            config_paths=[bad_env],
            key_file=key_file,
        )

    bundle_path = tmp_path / "good.afbak"
    create_encrypted_backup_bundle(
        source_db=src_db,
        output_bundle=bundle_path,
        key_file=key_file,
    )

    wrong_key = tmp_path / "wrong.txt"
    wrong_key.write_text("different-passphrase-material-999", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid key or tampered ciphertext"):
        verify_encrypted_backup_bundle(bundle_path, key_file=wrong_key)

    tampered = bytearray(bundle_path.read_bytes())
    tampered[-1] ^= 0xFF
    bundle_path.write_bytes(bytes(tampered))
    with pytest.raises(ValueError, match="does not match sidecar|tampered"):
        verify_encrypted_backup_bundle(
            bundle_path,
            key_file=key_file,
            sidecar_meta_path=tmp_path / "nonexistent.meta.json",
        )


def test_encrypted_dr_cli_scripts_and_monitoring_yaml_valid(tmp_path: Path) -> None:
    """DR CLI scripts round-trip cleanly and monitoring manifests parse."""
    src_db = tmp_path / "cli_src.db"
    SqliteGovernanceStore(db_path=src_db)
    art_dir = tmp_path / "arts"
    art_dir.mkdir()
    (art_dir / "item.patch").write_text("diff\n", encoding="utf-8")
    key_file = tmp_path / "cli.key"
    key_file.write_text("cli-passphrase-secret-1234567890", encoding="utf-8")
    bundle = tmp_path / "cli.afbak"

    backup_run = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "scripts/dr_backup.py",
            "--source-db",
            str(src_db),
            "--output",
            str(bundle),
            "--artifacts-dir",
            str(art_dir),
            "--key-file",
            str(key_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(backup_run.stdout)["component_counts"]["artifacts"] == 1

    verify_run = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "scripts/dr_restore.py",
            "--bundle",
            str(bundle),
            "--key-file",
            str(key_file),
            "--verify-only",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(verify_run.stdout)["verified"] is True

    for bad_member in (
        "../escape.txt",
        "./../escape.txt",
        "artifacts/../escape.txt",
        "/etc/passwd",
        "artifacts\\win.txt",
    ):
        with pytest.raises(ValueError, match="Unsafe archive member"):
            _validate_archive_member_path(bad_member)

    prom_text = Path("deploy/monitoring/prometheus.yml").read_text(encoding="utf-8")
    alerts_text = Path("deploy/monitoring/prometheus-alerts.yml").read_text(
        encoding="utf-8"
    )
    assert "metrics_path: /api/v1/metrics/prometheus" in prom_text
    assert "/etc/prometheus/secrets/agentforge_metrics_token" in prom_text
    assert "AgentForgeExecutionBrokerFailures" in alerts_text
    assert "AgentForgeTLSCertificateExpiringSoon" in alerts_text
    if importlib.util.find_spec("yaml") is not None:
        import yaml

        prom = yaml.safe_load(prom_text)
        assert prom["scrape_configs"][0]["metrics_path"] == "/api/v1/metrics/prometheus"
        alerts = yaml.safe_load(alerts_text)
        assert len(alerts["groups"][0]["rules"]) >= 10
