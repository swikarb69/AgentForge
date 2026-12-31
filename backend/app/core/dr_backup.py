"""Coordinated encrypted disaster-recovery backup and verified atomic restore.

Packages an online WAL-consistent SQLite backup together with ``ARTIFACT_DIR``
files, optional workspace files, optional Keycloak PostgreSQL dump, and
explicitly non-secret configuration files inside a tarball encrypted with
AES-256-GCM (PBKDF2-HMAC-SHA256 derived key). Verifies authentication tags,
archive member safety, and per-file SHA-256 checksums before writing targets.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import os
import posixpath
import shutil
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from backend.app.core.config import is_forbidden_db_path
from backend.app.core.db_maintenance import (
    backup_sqlite_database,
    restore_sqlite_database,
)

_BUNDLE_MAGIC = b"AGENTFORGE_DR_V1"
_SALT_BYTES = 16
_NONCE_BYTES = 12
_PBKDF2_ITERATIONS = 600_000

_FORBIDDEN_CONFIG_NAMES = frozenset(
    {
        ".env",
        "secrets.json",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
    }
)
_FORBIDDEN_CONFIG_SUFFIXES = (".key", ".pem", ".secret", ".p12", ".pfx", ".db")


def _compute_bytes_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _derive_encryption_key(secret_material: bytes, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    return kdf.derive(secret_material)


def _load_secret_material(
    *,
    key_file: Path | None = None,
    passphrase: str | None = None,
) -> bytes:
    if key_file is not None and passphrase is not None:
        raise ValueError("Specify either key_file or passphrase, not both.")
    if key_file is not None:
        if key_file.is_symlink() or not key_file.is_file():
            raise ValueError(f"Encryption key file must be a regular file: {key_file}")
        raw = key_file.read_text(encoding="utf-8").strip()
        if len(raw) < 16:
            raise ValueError(
                "Encryption key file material must contain at least 16 characters."
            )
        return raw.encode("utf-8")
    if passphrase is not None:
        stripped = passphrase.strip()
        if len(stripped) < 16:
            raise ValueError("Passphrase must contain at least 16 characters.")
        return stripped.encode("utf-8")
    raise ValueError("Encrypted backup/restore requires key_file or passphrase.")


def _restrict_owner_mode(path: Path) -> None:
    if os.name == "posix":
        os.chmod(path, 0o600)


def _is_forbidden_config_path(rel_path: str, file_path: Path) -> bool:
    name_lower = file_path.name.lower()
    if name_lower in _FORBIDDEN_CONFIG_NAMES or name_lower.startswith(".env."):
        return True
    if name_lower.endswith(_FORBIDDEN_CONFIG_SUFFIXES):
        return True
    parts_lower = [part.lower() for part in Path(rel_path).parts]
    if "secrets" in parts_lower and name_lower not in (
        "readme.md",
        "docker-compose.secrets.example.yml",
    ):
        return True
    return False


def _validate_archive_member_path(member_name: str) -> str:
    if (
        not member_name
        or member_name.startswith("/")
        or "\\" in member_name
        or ":" in member_name
    ):
        raise ValueError(f"Unsafe archive member path rejected: {member_name!r}")
    trimmed = member_name
    while trimmed.startswith("./"):
        trimmed = trimmed[2:]
    normalized = posixpath.normpath(trimmed)
    if (
        not normalized
        or normalized in (".", "..")
        or normalized.startswith("/")
        or normalized.startswith("../")
        or "/../" in normalized
        or trimmed == ".."
        or trimmed.startswith("../")
        or "/../" in f"/{trimmed}"
    ):
        raise ValueError(f"Unsafe archive member path rejected: {member_name!r}")
    return normalized


def _add_bytes_to_tar(
    tar: tarfile.TarFile, arcname: str, payload: bytes
) -> dict[str, Any]:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(payload)
    info.mode = 0o600
    info.mtime = 0
    tar.addfile(info, io.BytesIO(payload))
    return {
        "archive_path": arcname,
        "size_bytes": len(payload),
        "sha256": _compute_bytes_sha256(payload),
    }


def _collect_directory_files(
    root_dir: Path,
    *,
    prefix: str,
    exclude_secrets: bool = False,
) -> list[tuple[Path, str]]:
    if not root_dir.exists():
        return []
    if root_dir.is_symlink() or not root_dir.is_dir():
        raise ValueError(f"Directory source must be a regular directory: {root_dir}")
    resolved_root = root_dir.resolve()
    items: list[tuple[Path, str]] = []
    for candidate in sorted(resolved_root.rglob("*")):
        if candidate.is_symlink():
            raise ValueError(f"Refusing symlink inside backup directory: {candidate}")
        if not candidate.is_file():
            continue
        rel_posix = candidate.relative_to(resolved_root).as_posix()
        arcname = f"{prefix}/{rel_posix}"
        if exclude_secrets and _is_forbidden_config_path(rel_posix, candidate):
            raise ValueError(
                f"Refusing secret-bearing config file in DR bundle: {candidate.name}"
            )
        items.append((candidate, arcname))
    return items


def create_encrypted_backup_bundle(
    *,
    source_db: Path,
    output_bundle: Path,
    artifacts_dir: Path | None = None,
    workspaces_dir: Path | None = None,
    keycloak_dump_file: Path | None = None,
    config_paths: list[Path] | None = None,
    key_file: Path | None = None,
    passphrase: str | None = None,
    write_sidecar_meta: bool = True,
) -> dict[str, Any]:
    """Create a coordinated, integrity-checked AES-256-GCM DR backup bundle."""
    started = time.monotonic()
    secret_bytes = _load_secret_material(key_file=key_file, passphrase=passphrase)

    if output_bundle.is_symlink():
        raise ValueError("Symlink output bundle paths are prohibited.")
    if is_forbidden_db_path(output_bundle):
        raise ValueError("Output bundle path cannot target active database.")
    out_resolved = output_bundle.resolve()
    out_resolved.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="af_dr_stage_") as stage_raw:
        stage_dir = Path(stage_raw)
        staged_db = stage_dir / "agentforge.db"
        db_manifest = backup_sqlite_database(source_db, staged_db, write_manifest=True)
        staged_db_manifest = stage_dir / "agentforge.db.sha256.json"

        entries: list[dict[str, Any]] = []
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
            db_bytes = staged_db.read_bytes()
            entries.append(
                {
                    "component": "sqlite_db",
                    **_add_bytes_to_tar(tar, "db/agentforge.db", db_bytes),
                }
            )
            db_mf_bytes = staged_db_manifest.read_bytes()
            entries.append(
                {
                    "component": "sqlite_db_manifest",
                    **_add_bytes_to_tar(
                        tar, "db/agentforge.db.sha256.json", db_mf_bytes
                    ),
                }
            )

            artifact_count = 0
            if artifacts_dir is not None and artifacts_dir.exists():
                for src_file, arcname in _collect_directory_files(
                    artifacts_dir, prefix="artifacts"
                ):
                    payload = src_file.read_bytes()
                    entries.append(
                        {
                            "component": "artifact",
                            "relative_path": src_file.relative_to(
                                artifacts_dir.resolve()
                            ).as_posix(),
                            **_add_bytes_to_tar(tar, arcname, payload),
                        }
                    )
                    artifact_count += 1

            workspace_count = 0
            if workspaces_dir is not None and workspaces_dir.exists():
                for src_file, arcname in _collect_directory_files(
                    workspaces_dir, prefix="workspaces"
                ):
                    payload = src_file.read_bytes()
                    entries.append(
                        {
                            "component": "workspace",
                            "relative_path": src_file.relative_to(
                                workspaces_dir.resolve()
                            ).as_posix(),
                            **_add_bytes_to_tar(tar, arcname, payload),
                        }
                    )
                    workspace_count += 1

            keycloak_included = False
            if keycloak_dump_file is not None:
                if keycloak_dump_file.is_symlink() or not keycloak_dump_file.is_file():
                    raise ValueError(
                        f"Keycloak dump must be a regular file: {keycloak_dump_file}"
                    )
                kc_bytes = keycloak_dump_file.read_bytes()
                entries.append(
                    {
                        "component": "keycloak_pg_dump",
                        **_add_bytes_to_tar(
                            tar, f"keycloak/{keycloak_dump_file.name}", kc_bytes
                        ),
                    }
                )
                keycloak_included = True

            config_count = 0
            for cfg_path in config_paths or []:
                if cfg_path.is_symlink():
                    raise ValueError(f"Symlink config path rejected: {cfg_path}")
                if cfg_path.is_dir():
                    for src_file, arcname in _collect_directory_files(
                        cfg_path,
                        prefix=f"config/{cfg_path.name}",
                        exclude_secrets=True,
                    ):
                        payload = src_file.read_bytes()
                        entries.append(
                            {
                                "component": "config",
                                "relative_path": arcname.removeprefix("config/"),
                                **_add_bytes_to_tar(tar, arcname, payload),
                            }
                        )
                        config_count += 1
                elif cfg_path.is_file():
                    if _is_forbidden_config_path(cfg_path.name, cfg_path):
                        raise ValueError(
                            "Refusing secret-bearing config file in DR bundle: "
                            f"{cfg_path.name}"
                        )
                    payload = cfg_path.read_bytes()
                    arcname = f"config/{cfg_path.name}"
                    entries.append(
                        {
                            "component": "config",
                            "relative_path": cfg_path.name,
                            **_add_bytes_to_tar(tar, arcname, payload),
                        }
                    )
                    config_count += 1
                else:
                    raise FileNotFoundError(f"Config path not found: {cfg_path}")

            bundle_manifest: dict[str, Any] = {
                "format": "agentforge-dr-v1",
                "created_at": datetime.now(UTC).isoformat(),
                "source_schema_version": db_manifest["source_schema_version"],
                "source_state_digest": db_manifest["source_state_digest"],
                "db_table_counts": db_manifest["table_counts"],
                "component_counts": {
                    "sqlite_db": 1,
                    "artifacts": artifact_count,
                    "workspaces": workspace_count,
                    "keycloak_pg_dump": 1 if keycloak_included else 0,
                    "config": config_count,
                },
                "entries": entries,
            }
            manifest_bytes = (
                json.dumps(bundle_manifest, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            _add_bytes_to_tar(tar, "bundle_manifest.json", manifest_bytes)

        plaintext_tar = tar_buf.getvalue()
        plaintext_sha256 = _compute_bytes_sha256(plaintext_tar)

        salt = os.urandom(_SALT_BYTES)
        nonce = os.urandom(_NONCE_BYTES)
        aes_key = _derive_encryption_key(secret_bytes, salt)
        header = _BUNDLE_MAGIC + salt + nonce
        ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext_tar, header)
        bundle_bytes = header + ciphertext

        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=f".{out_resolved.name}.",
            suffix=".tmp",
            dir=str(out_resolved.parent),
        )
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_bytes(bundle_bytes)
            os.replace(tmp_path, out_resolved)
            _restrict_owner_mode(out_resolved)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

    ciphertext_sha256 = _compute_file_sha256(out_resolved)
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    summary: dict[str, Any] = {
        "bundle_file": str(out_resolved),
        "bundle_size_bytes": len(bundle_bytes),
        "bundle_sha256": ciphertext_sha256,
        "plaintext_tar_sha256": plaintext_sha256,
        "encryption": "AES-256-GCM+PBKDF2-SHA256",
        "created_at": bundle_manifest["created_at"],
        "source_schema_version": db_manifest["source_schema_version"],
        "source_state_digest": db_manifest["source_state_digest"],
        "component_counts": bundle_manifest["component_counts"],
        "duration_ms": elapsed_ms,
    }
    if write_sidecar_meta:
        meta_path = Path(f"{out_resolved}.meta.json")
        meta_fd, meta_tmp_name = tempfile.mkstemp(
            prefix=f".{meta_path.name}.",
            suffix=".tmp",
            dir=str(meta_path.parent),
        )
        meta_tmp = Path(meta_tmp_name)
        try:
            with os.fdopen(meta_fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(summary, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(meta_tmp, meta_path)
            _restrict_owner_mode(meta_path)
        except Exception:
            with contextlib.suppress(OSError):
                meta_tmp.unlink(missing_ok=True)
            raise
    return summary


def _decrypt_and_parse_bundle(
    bundle_path: Path,
    *,
    key_file: Path | None = None,
    passphrase: str | None = None,
    sidecar_meta_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    secret_bytes = _load_secret_material(key_file=key_file, passphrase=passphrase)
    if bundle_path.is_symlink() or not bundle_path.is_file():
        raise ValueError(f"Encrypted backup bundle not found: {bundle_path}")

    resolved_bundle = bundle_path.resolve()
    raw = resolved_bundle.read_bytes()
    header_len = len(_BUNDLE_MAGIC) + _SALT_BYTES + _NONCE_BYTES
    if len(raw) <= header_len or raw[: len(_BUNDLE_MAGIC)] != _BUNDLE_MAGIC:
        raise ValueError("Invalid encrypted backup bundle header.")

    actual_bundle_sha = _compute_bytes_sha256(raw)
    meta_candidate = sidecar_meta_path or Path(f"{resolved_bundle}.meta.json")
    if meta_candidate.exists():
        if meta_candidate.is_symlink() or not meta_candidate.is_file():
            raise ValueError("Bundle metadata sidecar must be a regular file.")
        meta_obj = json.loads(meta_candidate.read_text(encoding="utf-8"))
        expected_bundle_sha = str(meta_obj.get("bundle_sha256", "")).lower()
        if not hmac.compare_digest(expected_bundle_sha, actual_bundle_sha):
            raise ValueError(
                "Encrypted bundle SHA-256 does not match sidecar metadata."
            )

    salt_start = len(_BUNDLE_MAGIC)
    nonce_start = salt_start + _SALT_BYTES
    header = raw[:header_len]
    salt = raw[salt_start:nonce_start]
    nonce = raw[nonce_start:header_len]
    ciphertext = raw[header_len:]

    aes_key = _derive_encryption_key(secret_bytes, salt)
    try:
        plaintext_tar = AESGCM(aes_key).decrypt(nonce, ciphertext, header)
    except InvalidTag as exc:
        raise ValueError(
            "Bundle decryption failed: invalid key or tampered ciphertext."
        ) from exc

    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(plaintext_tar), mode="r:gz") as tar:
        for member in tar.getmembers():
            if member.issym() or member.islnk() or not member.isreg():
                raise ValueError(
                    f"Unsupported non-regular tar member rejected: {member.name!r}"
                )
            norm_name = _validate_archive_member_path(member.name)
            extracted = tar.extractfile(member)
            if extracted is None:
                raise ValueError(f"Unreadable archive member: {norm_name}")
            files[norm_name] = extracted.read()

    if "bundle_manifest.json" not in files:
        raise ValueError("Encrypted bundle missing bundle_manifest.json.")
    manifest = json.loads(files["bundle_manifest.json"].decode("utf-8"))
    if manifest.get("format") != "agentforge-dr-v1":
        raise ValueError("Unsupported encrypted bundle manifest format.")

    expected_entries = manifest.get("entries")
    if not isinstance(expected_entries, list):
        raise ValueError("Bundle manifest entries must be a list.")

    seen_paths: set[str] = set()
    for entry in expected_entries:
        arcpath = _validate_archive_member_path(str(entry["archive_path"]))
        if arcpath not in files:
            raise ValueError(f"Bundle missing expected member: {arcpath}")
        payload = files[arcpath]
        if len(payload) != int(entry["size_bytes"]):
            raise ValueError(f"Size mismatch for archive member: {arcpath}")
        if not hmac.compare_digest(
            _compute_bytes_sha256(payload), str(entry["sha256"]).lower()
        ):
            raise ValueError(f"SHA-256 mismatch for archive member: {arcpath}")
        seen_paths.add(arcpath)

    unexpected = set(files.keys()) - seen_paths - {"bundle_manifest.json"}
    if unexpected:
        raise ValueError(
            f"Unexpected unmanifested files in archive: {sorted(unexpected)}"
        )

    return manifest, files


def verify_encrypted_backup_bundle(
    bundle_path: Path,
    *,
    key_file: Path | None = None,
    passphrase: str | None = None,
    sidecar_meta_path: Path | None = None,
) -> dict[str, Any]:
    """Verify decryption, archive safety, and all member SHA-256 checksums."""
    manifest, _files = _decrypt_and_parse_bundle(
        bundle_path,
        key_file=key_file,
        passphrase=passphrase,
        sidecar_meta_path=sidecar_meta_path,
    )
    return {
        "verified": True,
        "format": manifest["format"],
        "created_at": manifest["created_at"],
        "source_schema_version": manifest["source_schema_version"],
        "source_state_digest": manifest["source_state_digest"],
        "component_counts": manifest["component_counts"],
    }


def _restore_directory_entries(
    files: dict[str, bytes],
    entries: list[dict[str, Any]],
    *,
    component_name: str,
    target_dir: Path,
    clean_target: bool = False,
) -> int:
    selected = [e for e in entries if e.get("component") == component_name]
    resolved_target = target_dir.resolve()
    if clean_target and resolved_target.exists():
        shutil.rmtree(resolved_target)
    resolved_target.mkdir(parents=True, exist_ok=True)
    restored = 0
    for entry in selected:
        rel_path = _validate_archive_member_path(str(entry["relative_path"]))
        dest = (resolved_target / rel_path).resolve()
        if not dest.is_relative_to(resolved_target):
            raise ValueError(f"Path traversal detected during restore: {rel_path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(files[str(entry["archive_path"])])
        _restrict_owner_mode(dest)
        restored += 1
    return restored


def restore_encrypted_backup_bundle(
    *,
    bundle_path: Path,
    target_db: Path,
    target_artifacts_dir: Path | None = None,
    target_workspaces_dir: Path | None = None,
    target_keycloak_dump: Path | None = None,
    target_config_dir: Path | None = None,
    key_file: Path | None = None,
    passphrase: str | None = None,
    sidecar_meta_path: Path | None = None,
    create_pre_restore_backup: bool = True,
    clean_target_dirs: bool = False,
) -> dict[str, Any]:
    """Decrypt, verify, and atomically restore coordinated AgentForge DR state."""
    started = time.monotonic()
    if is_forbidden_db_path(target_db):
        raise ValueError(
            f"Refusing to overwrite protected application database: {target_db}"
        )

    manifest, files = _decrypt_and_parse_bundle(
        bundle_path,
        key_file=key_file,
        passphrase=passphrase,
        sidecar_meta_path=sidecar_meta_path,
    )

    with tempfile.TemporaryDirectory(prefix="af_dr_restore_") as stage_raw:
        stage_dir = Path(stage_raw)
        staged_db = stage_dir / "agentforge.db"
        staged_manifest = stage_dir / "agentforge.db.sha256.json"
        staged_db.write_bytes(files["db/agentforge.db"])
        staged_manifest.write_bytes(files["db/agentforge.db.sha256.json"])

        db_result = restore_sqlite_database(
            staged_db,
            target_db,
            manifest_path=staged_manifest,
            create_pre_restore_backup=create_pre_restore_backup,
            require_manifest=True,
        )

    entries: list[dict[str, Any]] = manifest["entries"]
    artifacts_restored = 0
    if target_artifacts_dir is not None:
        artifacts_restored = _restore_directory_entries(
            files,
            entries,
            component_name="artifact",
            target_dir=target_artifacts_dir,
            clean_target=clean_target_dirs,
        )

    workspaces_restored = 0
    if target_workspaces_dir is not None:
        workspaces_restored = _restore_directory_entries(
            files,
            entries,
            component_name="workspace",
            target_dir=target_workspaces_dir,
            clean_target=clean_target_dirs,
        )

    keycloak_restored = False
    kc_entries = [e for e in entries if e.get("component") == "keycloak_pg_dump"]
    if target_keycloak_dump is not None and kc_entries:
        target_keycloak_dump.parent.mkdir(parents=True, exist_ok=True)
        target_keycloak_dump.write_bytes(files[str(kc_entries[0]["archive_path"])])
        _restrict_owner_mode(target_keycloak_dump)
        keycloak_restored = True

    configs_restored = 0
    if target_config_dir is not None:
        configs_restored = _restore_directory_entries(
            files,
            entries,
            component_name="config",
            target_dir=target_config_dir,
            clean_target=clean_target_dirs,
        )

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    return {
        "restored": True,
        "db_result": db_result,
        "artifacts_restored": artifacts_restored,
        "workspaces_restored": workspaces_restored,
        "keycloak_dump_restored": keycloak_restored,
        "configs_restored": configs_restored,
        "duration_ms": elapsed_ms,
    }
