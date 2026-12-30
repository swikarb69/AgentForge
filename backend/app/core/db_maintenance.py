"""Verified SQLite online backup and atomic restore utilities."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.app.core.config import is_forbidden_db_path

_VALID_TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALID_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
logger = logging.getLogger(__name__)


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _restrict_file_permissions(path: Path) -> None:
    """Restrict database/backup file mode to owner read/write on POSIX."""
    if os.name == "posix":
        os.chmod(path, 0o600)


def _encode_sqlite_cell(val: Any) -> Any:
    if isinstance(val, bytes):
        return {"__bytes_hex__": val.hex()}
    return val


def compute_sqlite_state_digest(conn: sqlite3.Connection) -> tuple[str, int]:
    """Compute canonical SHA-256 digest of schema, table rows, and max version."""
    hasher = hashlib.sha256()
    master_rows = conn.execute(
        """
        SELECT type, name, COALESCE(sql, '')
        FROM sqlite_master
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type ASC, name ASC
        """
    ).fetchall()
    for obj_type, name, sql in master_rows:
        line = json.dumps(
            ["ddl", str(obj_type), str(name), str(sql)],
            separators=(",", ":"),
            ensure_ascii=True,
        )
        hasher.update(line.encode("utf-8"))

    schema_ver = 0
    has_mig = conn.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'schema_migrations'
        """
    ).fetchone()
    if has_mig is not None:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        schema_ver = int(row[0]) if row is not None else 0

    tables = [str(r[1]) for r in master_rows if str(r[0]) == "table"]
    for table in sorted(tables):
        if not _VALID_TABLE_NAME.fullmatch(table):
            raise ValueError(f"Unsafe SQLite table identifier rejected: {table!r}")
        hasher.update(f"table:{table}\n".encode())
        try:
            rows = conn.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid ASC'  # noqa: S608  # nosec B608
            ).fetchall()
        except sqlite3.OperationalError:
            rows = sorted(
                conn.execute(
                    f'SELECT * FROM "{table}"'  # noqa: S608  # nosec B608
                ).fetchall(),
                key=lambda r: json.dumps(
                    [_encode_sqlite_cell(c) for c in r],
                    separators=(",", ":"),
                    ensure_ascii=True,
                ),
            )
        for row_vals in rows:
            encoded = json.dumps(
                [_encode_sqlite_cell(c) for c in row_vals],
                separators=(",", ":"),
                ensure_ascii=True,
            )
            hasher.update(encoded.encode("utf-8"))

    return hasher.hexdigest(), schema_ver


def _inspect_sqlite_file(
    db_path: Path,
) -> tuple[str, dict[str, int], str, int]:
    """Run PRAGMA integrity_check, row counts, and canonical state digest."""
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        integ = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        counts: dict[str, int] = {}
        for table in sorted(tables):
            if not _VALID_TABLE_NAME.fullmatch(table):
                raise ValueError(f"Unsafe SQLite table identifier rejected: {table!r}")
            # Table names come strictly from sqlite_master and match [A-Za-z0-9_]+.
            row = conn.execute(
                f'SELECT COUNT(*) FROM "{table}"'  # noqa: S608  # nosec B608
            ).fetchone()
            counts[table] = int(row[0])
        state_digest, schema_ver = compute_sqlite_state_digest(conn)
        return integ, counts, state_digest, schema_ver
    finally:
        conn.close()


def backup_sqlite_database(
    source_db: Path,
    dest_db: Path,
    *,
    write_manifest: bool = True,
    expected_state_digest: str | None = None,
) -> dict[str, Any]:
    """Create an online WAL-consistent SQLite backup with SHA-256 verification."""
    if is_forbidden_db_path(dest_db):
        raise ValueError(
            f"Refusing to overwrite protected application database: {dest_db}"
        )
    src = source_db.resolve()
    dest = dest_db.resolve()
    if src == dest:
        raise ValueError("Source and destination database paths must be distinct.")
    if source_db.is_symlink() or dest_db.is_symlink():
        raise ValueError("Symlink database paths are prohibited.")
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {src}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent)
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    tmp_manifest_path: Path | None = None

    try:
        src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
        try:
            src_conn.execute("PRAGMA busy_timeout=30000")
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        integ, counts, snap_state_digest, snap_schema_ver = _inspect_sqlite_file(
            tmp_path
        )
        if integ != "ok":
            raise RuntimeError(f"Backup integrity check failed: {integ}")
        if expected_state_digest is not None and not hmac.compare_digest(
            expected_state_digest, snap_state_digest
        ):
            raise RuntimeError(
                "Source database mutated while creating pre-migration backup."
            )

        backup_size = tmp_path.stat().st_size
        backup_sha = _compute_sha256(tmp_path)
        manifest: dict[str, Any] = {
            "backup_file": str(dest),
            "source_db": str(src),
            "source_schema_version": snap_schema_ver,
            "source_state_digest": snap_state_digest,
            "size_bytes": backup_size,
            "sha256": backup_sha,
            "integrity_check": integ,
            "table_counts": counts,
            "created_at": datetime.now(UTC).isoformat(),
        }

        if write_manifest:
            mf_fd, mf_name = tempfile.mkstemp(
                prefix=f".{dest.name}.manifest.", suffix=".tmp", dir=str(dest.parent)
            )
            tmp_manifest_path = Path(mf_name)
            manifest_text = json.dumps(manifest, indent=2) + "\n"
            with os.fdopen(mf_fd, "w", encoding="utf-8") as handle:
                handle.write(manifest_text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, dest)
            _restrict_file_permissions(dest)
            manifest_path = Path(f"{dest}.sha256.json")
            os.replace(tmp_manifest_path, manifest_path)
            _restrict_file_permissions(manifest_path)
        else:
            os.replace(tmp_path, dest)
            _restrict_file_permissions(dest)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        if tmp_manifest_path is not None:
            with contextlib.suppress(OSError):
                if tmp_manifest_path.exists():
                    tmp_manifest_path.unlink(missing_ok=True)
        raise

    return manifest


def _validate_manifest_schema(manifest_data: Any, *, actual_size: int) -> str:
    """Validate backup manifest structure and return expected SHA-256 hex digest."""
    if not isinstance(manifest_data, dict):
        raise ValueError("Backup manifest must be a JSON object.")
    expected_sha = str(manifest_data.get("sha256", "")).strip().lower()
    if not _VALID_SHA256_HEX.fullmatch(expected_sha):
        raise ValueError("Backup manifest missing valid 64-char hex 'sha256'.")
    size_val = manifest_data.get("size_bytes")
    if not isinstance(size_val, int) or size_val != actual_size:
        raise ValueError("Backup manifest 'size_bytes' does not match backup file.")
    if manifest_data.get("integrity_check") != "ok":
        raise ValueError("Backup manifest does not attest integrity_check=='ok'.")
    if not isinstance(manifest_data.get("table_counts"), dict):
        raise ValueError("Backup manifest missing valid 'table_counts' dictionary.")
    return expected_sha


def verify_sqlite_backup(
    backup_db: Path,
    *,
    manifest_path: Path | None = None,
    require_manifest: bool = True,
    expected_source_db: Path | None = None,
    expected_schema_version: int | None = None,
    expected_state_digest: str | None = None,
) -> dict[str, Any]:
    """Verify SQLite backup integrity and mandatory SHA-256 manifest match."""
    if backup_db.is_symlink():
        raise ValueError("Symlink backup paths are prohibited.")
    bak = backup_db.resolve()
    if not bak.exists() or not bak.is_file():
        raise FileNotFoundError(f"Backup file not found: {bak}")

    actual_size = bak.stat().st_size
    actual_sha = _compute_sha256(bak)
    resolved_manifest = manifest_path or Path(f"{bak}.sha256.json")
    manifest_verified = False
    manifest_data: dict[str, Any] | None = None

    if resolved_manifest.exists():
        if resolved_manifest.is_symlink() or not resolved_manifest.is_file():
            raise ValueError("Backup manifest path must be a regular file.")
        manifest_data = json.loads(resolved_manifest.read_text(encoding="utf-8"))
        expected_sha = _validate_manifest_schema(manifest_data, actual_size=actual_size)
        if not hmac.compare_digest(expected_sha, actual_sha):
            raise ValueError(f"Backup checksum mismatch against {resolved_manifest}.")
        if expected_source_db is not None:
            if manifest_data.get("source_db") != str(expected_source_db.resolve()):
                raise ValueError(
                    "Backup manifest source_db does not match target database."
                )
        if expected_schema_version is not None:
            if manifest_data.get("source_schema_version") != expected_schema_version:
                raise ValueError(
                    "Backup manifest source_schema_version does not match."
                )
        if expected_state_digest is not None:
            m_digest = str(manifest_data.get("source_state_digest", ""))
            if not hmac.compare_digest(m_digest, expected_state_digest):
                raise ValueError(
                    "Backup manifest source_state_digest does not match database state."
                )
        manifest_verified = True
    elif require_manifest:
        raise ValueError(
            f"Required backup manifest not found: {resolved_manifest}. "
            "Pass require_manifest=False / --allow-unverified-legacy only for "
            "explicit legacy recovery."
        )
    else:
        logger.warning(
            "Proceeding with unverified legacy SQLite backup without manifest: %s",
            bak.name,
        )

    integ, counts, snap_state_digest, snap_schema_ver = _inspect_sqlite_file(bak)
    if integ != "ok":
        raise RuntimeError(f"Backup integrity check failed: {integ}")
    if expected_state_digest is not None and not hmac.compare_digest(
        snap_state_digest, expected_state_digest
    ):
        raise ValueError(
            "Backup SQLite content digest does not match expected database state."
        )

    return {
        "backup_file": str(bak),
        "size_bytes": actual_size,
        "sha256": actual_sha,
        "manifest_verified": manifest_verified,
        "integrity_check": integ,
        "table_counts": counts,
        "source_schema_version": snap_schema_ver,
        "source_state_digest": snap_state_digest,
        "manifest": manifest_data,
    }


def restore_sqlite_database(
    backup_db: Path,
    target_db: Path,
    *,
    manifest_path: Path | None = None,
    create_pre_restore_backup: bool = True,
    require_manifest: bool = True,
) -> dict[str, Any]:
    """Restore a verified SQLite backup atomically to ``target_db``."""
    if is_forbidden_db_path(target_db):
        raise ValueError(
            f"Refusing to overwrite protected application database: {target_db}"
        )
    if backup_db.is_symlink() or target_db.is_symlink():
        raise ValueError("Symlink database paths are prohibited.")
    bak = backup_db.resolve()
    target = target_db.resolve()
    if bak == target:
        raise ValueError("Backup and target database paths must be distinct.")

    verified = verify_sqlite_backup(
        bak, manifest_path=manifest_path, require_manifest=require_manifest
    )
    target.parent.mkdir(parents=True, exist_ok=True)

    pre_restore_manifest: dict[str, Any] | None = None
    if create_pre_restore_backup and target.exists():
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        pre_restore_path = target.with_name(f"{target.name}.pre-restore.{ts}.bak")
        pre_restore_manifest = backup_sqlite_database(target, pre_restore_path)

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.restore.", suffix=".tmp", dir=str(target.parent)
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    try:
        src_conn = sqlite3.connect(f"file:{bak}?mode=ro", uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        # Remove stale WAL/SHM sidecars matching target before atomic swap.
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{target}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

        os.replace(tmp_path, target)
        _restrict_file_permissions(target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    post_integ, post_counts, _, _ = _inspect_sqlite_file(target)
    if post_integ != "ok":
        raise RuntimeError(f"Post-restore integrity check failed: {post_integ}")

    return {
        "restored_target": str(target),
        "source_sha256": verified["sha256"],
        "manifest_verified": verified["manifest_verified"],
        "post_restore_integrity": post_integ,
        "table_counts": post_counts,
        "pre_restore_backup": (
            pre_restore_manifest["backup_file"] if pre_restore_manifest else None
        ),
    }
