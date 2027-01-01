"""Additive, verified zero-cost local encrypted backup automation.

Builds on ``backend.app.core.dr_backup`` without altering encryption strength,
never deletes or overwrites existing backup files, prevents overlapping backup
runs via an exclusive PID/lease lockfile, verifies free disk space before
writing, and confirms decryptability + SHA-256 manifest integrity afterward.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.app.approval.governance_store import _pid_is_alive
from backend.app.core.config import is_forbidden_db_path
from backend.app.core.dr_backup import (
    create_encrypted_backup_bundle,
    verify_encrypted_backup_bundle,
)

DEFAULT_BACKUP_DIR = Path(r"F:\AgentForgeBackups")
DEFAULT_MIN_FREE_BYTES = 256 * 1024 * 1024  # 256 MiB safety floor


class BackupAutomationError(RuntimeError):
    """Typed error carrying deterministic operational exit codes."""

    def __init__(self, message: str, *, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


EXIT_OK = 0
EXIT_VALIDATION_ERROR = 2
EXIT_LOCK_CONFLICT = 3
EXIT_DISK_SPACE_ERROR = 4
EXIT_VERIFICATION_ERROR = 5


def _directory_size_bytes(path: Path | None) -> int:
    if path is None or not path.exists() or not path.is_dir():
        return 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            total += item.stat().st_size
    return total


def _is_stale_lock(lock_data: dict[str, Any]) -> bool:
    pid = lock_data.get("pid")
    expires_at = lock_data.get("expires_at")
    if isinstance(pid, int) and not _pid_is_alive(pid):
        return True
    if isinstance(expires_at, (int, float)) and time.time() > float(expires_at):
        if isinstance(pid, int) and _pid_is_alive(pid):
            return False
        return True
    return False


@contextmanager
def _exclusive_backup_lock(
    lock_path: Path, *, lease_seconds: float = 1800.0
) -> Iterator[None]:
    """Acquire non-overlapping local backup lock without clobbering live runs."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    owner_id = f"backup-{os.getpid()}-{uuid4().hex[:8]}"
    payload = {
        "owner_id": owner_id,
        "pid": os.getpid(),
        "created_at": datetime.now(UTC).isoformat(),
        "expires_at": time.time() + lease_seconds,
    }
    encoded = json.dumps(payload, indent=2) + "\n"

    acquired = False
    for _attempt in range(2):
        try:
            fd = os.open(
                str(lock_path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            try:
                os.write(fd, encoded.encode("utf-8"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                existing = {}
            if isinstance(existing, dict) and _is_stale_lock(existing):
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)
                continue
            raise BackupAutomationError(
                f"Another backup operation holds lock: {lock_path}",
                exit_code=EXIT_LOCK_CONFLICT,
            ) from None

    if not acquired:
        raise BackupAutomationError(
            f"Unable to acquire exclusive backup lock: {lock_path}",
            exit_code=EXIT_LOCK_CONFLICT,
        )
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            if lock_path.exists():
                current = json.loads(lock_path.read_text(encoding="utf-8"))
                if isinstance(current, dict) and current.get("owner_id") == owner_id:
                    lock_path.unlink(missing_ok=True)


def build_unique_bundle_path(
    backup_dir: Path,
    *,
    prefix: str = "agentforge-backup",
    now: datetime | None = None,
) -> Path:
    """Construct a unique timestamped ``.afbak`` path; fail if collision occurs."""
    ts = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    suffix = uuid4().hex[:6]
    candidate = backup_dir / f"{prefix}-{ts}-{suffix}.afbak"
    meta_candidate = Path(f"{candidate}.meta.json")
    if candidate.exists() or meta_candidate.exists():
        raise BackupAutomationError(
            f"Refusing to overwrite existing backup artifact: {candidate}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    return candidate


def check_backup_disk_space(
    backup_dir: Path,
    *,
    source_db: Path,
    artifacts_dir: Path | None = None,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
) -> dict[str, int]:
    """Ensure destination volume has safe headroom before staging backup."""
    probe_dir = backup_dir if backup_dir.exists() else backup_dir.parent
    if not probe_dir.exists():
        probe_dir = Path(backup_dir.anchor or ".")
    usage = shutil.disk_usage(probe_dir)
    db_bytes = source_db.stat().st_size if source_db.exists() else 0
    art_bytes = _directory_size_bytes(artifacts_dir)
    required = max(min_free_bytes, (db_bytes * 3) + (art_bytes * 2))
    if usage.free < required:
        raise BackupAutomationError(
            f"Insufficient free disk space in {probe_dir}: "
            f"{usage.free} bytes free < {required} bytes required.",
            exit_code=EXIT_DISK_SPACE_ERROR,
        )
    return {
        "free_bytes": int(usage.free),
        "required_bytes": int(required),
        "source_db_bytes": int(db_bytes),
        "artifacts_bytes": int(art_bytes),
    }


def resolve_backup_key_file(explicit_key_file: Path | None = None) -> Path:
    """Resolve encryption key file from explicit path or AGENTFORGE_DR_KEY_FILE."""
    candidate = explicit_key_file
    if candidate is None:
        env_val = os.environ.get("AGENTFORGE_DR_KEY_FILE", "").strip()
        if env_val:
            candidate = Path(env_val)
    if candidate is None:
        raise BackupAutomationError(
            "Missing key file: pass --key-file or set AGENTFORGE_DR_KEY_FILE. "
            "Passphrases must never be passed directly on command lines.",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    if candidate.is_symlink() or not candidate.is_file():
        raise BackupAutomationError(
            f"Encryption key file must be an existing regular file: {candidate}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    return candidate


def _acquire_and_run_backup(
    *,
    source_db: Path,
    backup_dir: Path,
    artifacts_dir: Path | None,
    workspaces_dir: Path | None,
    keycloak_dump_file: Path | None,
    config_paths: list[Path] | None,
    resolved_key_file: Path,
    output_bundle: Path | None,
    disk_info: dict[str, int],
) -> dict[str, Any]:
    target_bundle = (
        output_bundle
        if output_bundle is not None
        else build_unique_bundle_path(backup_dir)
    )
    if target_bundle.exists() or Path(f"{target_bundle}.meta.json").exists():
        raise BackupAutomationError(
            f"Refusing to overwrite existing backup file: {target_bundle}",
            exit_code=EXIT_VALIDATION_ERROR,
        )

    try:
        create_summary = create_encrypted_backup_bundle(
            source_db=source_db,
            output_bundle=target_bundle,
            artifacts_dir=artifacts_dir,
            workspaces_dir=workspaces_dir,
            keycloak_dump_file=keycloak_dump_file,
            config_paths=config_paths,
            key_file=resolved_key_file,
            write_sidecar_meta=True,
        )
    except BackupAutomationError:
        raise
    except Exception as exc:
        raise BackupAutomationError(
            f"Encrypted backup creation failed: {exc}",
            exit_code=EXIT_VALIDATION_ERROR,
        ) from exc

    try:
        verify_summary = verify_encrypted_backup_bundle(
            target_bundle,
            key_file=resolved_key_file,
        )
    except Exception as exc:
        raise BackupAutomationError(
            f"Post-backup decryption/integrity verification failed: {exc}",
            exit_code=EXIT_VERIFICATION_ERROR,
        ) from exc

    if not verify_summary.get("verified"):
        raise BackupAutomationError(
            "Post-backup verification returned verified=False.",
            exit_code=EXIT_VERIFICATION_ERROR,
        )

    redacted_result = {
        "status": "success",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "bundle_file": str(target_bundle),
        "bundle_size_bytes": create_summary["bundle_size_bytes"],
        "bundle_sha256": create_summary["bundle_sha256"],
        "source_schema_version": create_summary["source_schema_version"],
        "source_state_digest": create_summary["source_state_digest"],
        "component_counts": create_summary["component_counts"],
        "verified": True,
        "disk_free_bytes_pre": disk_info["free_bytes"],
    }
    history_file = backup_dir / "backup-history.jsonl"
    with history_file.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(redacted_result, sort_keys=True) + "\n")

    return redacted_result


def run_automated_backup(
    *,
    source_db: Path,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    artifacts_dir: Path | None = None,
    workspaces_dir: Path | None = None,
    keycloak_dump_file: Path | None = None,
    config_paths: list[Path] | None = None,
    key_file: Path | None = None,
    output_bundle: Path | None = None,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    acquire_lock: bool = True,
) -> dict[str, Any]:
    """Execute additive encrypted backup, self-verify decryption, and log summary."""
    if not source_db.exists() or not source_db.is_file():
        raise BackupAutomationError(
            f"Source SQLite database not found: {source_db}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    resolved_key_file = resolve_backup_key_file(key_file)
    if is_forbidden_db_path(backup_dir):
        raise BackupAutomationError(
            "Backup directory cannot overlap protected database path.",
            exit_code=EXIT_VALIDATION_ERROR,
        )

    backup_dir.mkdir(parents=True, exist_ok=True)
    disk_info = check_backup_disk_space(
        backup_dir,
        source_db=source_db,
        artifacts_dir=artifacts_dir,
        min_free_bytes=min_free_bytes,
    )

    if acquire_lock:
        lock_path = backup_dir / ".agentforge-backup.lock"
        with _exclusive_backup_lock(lock_path):
            return _acquire_and_run_backup(
                source_db=source_db,
                backup_dir=backup_dir,
                artifacts_dir=artifacts_dir,
                workspaces_dir=workspaces_dir,
                keycloak_dump_file=keycloak_dump_file,
                config_paths=config_paths,
                resolved_key_file=resolved_key_file,
                output_bundle=output_bundle,
                disk_info=disk_info,
            )
    return _acquire_and_run_backup(
        source_db=source_db,
        backup_dir=backup_dir,
        artifacts_dir=artifacts_dir,
        workspaces_dir=workspaces_dir,
        keycloak_dump_file=keycloak_dump_file,
        config_paths=config_paths,
        resolved_key_file=resolved_key_file,
        output_bundle=output_bundle,
        disk_info=disk_info,
    )
