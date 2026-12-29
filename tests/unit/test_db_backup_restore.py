"""Unit tests for verified online SQLite backup and atomic restore utilities."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from backend.app.core.db_maintenance import (
    backup_sqlite_database,
    restore_sqlite_database,
    verify_sqlite_backup,
)


def _create_wal_sqlite(db_path: Path, value: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS items "
            "(id INTEGER PRIMARY KEY, val TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO items (val) VALUES (?)", (value,))
        conn.commit()
    finally:
        conn.close()


def test_backup_verify_and_restore_roundtrip(tmp_path: Path) -> None:
    """Verify online WAL backup, SHA-256 manifest, tamper detection, and restore."""
    live_db = tmp_path / "live.db"
    backup_db = tmp_path / "backups" / "live.bak.db"
    _create_wal_sqlite(live_db, "v1-initial")

    manifest = backup_sqlite_database(live_db, backup_db)
    assert manifest["integrity_check"] == "ok"
    assert manifest["table_counts"]["items"] == 1
    assert Path(f"{backup_db}.sha256.json").exists()

    verified = verify_sqlite_backup(backup_db)
    assert verified["sha256"] == manifest["sha256"]

    # Mutate live database to simulate bad state before restoring
    _create_wal_sqlite(live_db, "v2-unwanted")
    restored = restore_sqlite_database(backup_db, live_db)
    assert restored["post_restore_integrity"] == "ok"
    assert restored["table_counts"]["items"] == 1
    assert restored["pre_restore_backup"] is not None
    assert Path(restored["pre_restore_backup"]).exists()

    # Check tampered manifest fails closed cleanly
    manifest_file = Path(f"{backup_db}.sha256.json")
    tampered = json.loads(manifest_file.read_text(encoding="utf-8"))
    tampered["sha256"] = "0" * 64
    manifest_file.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_sqlite_backup(backup_db)

    # Malformed manifest fields must be rejected
    manifest_file.write_text('{"sha256": "short"}', encoding="utf-8")
    with pytest.raises(ValueError, match="missing valid 64-char hex"):
        verify_sqlite_backup(backup_db)

    # Missing manifest must fail closed unless require_manifest=False legacy opt-in
    manifest_file.unlink()
    with pytest.raises(ValueError, match="Required backup manifest not found"):
        verify_sqlite_backup(backup_db)
    with pytest.raises(ValueError, match="Required backup manifest not found"):
        restore_sqlite_database(backup_db, tmp_path / "blocked.db")

    legacy_ok = restore_sqlite_database(
        backup_db, tmp_path / "legacy_recovered.db", require_manifest=False
    )
    assert legacy_ok["manifest_verified"] is False
    assert legacy_ok["post_restore_integrity"] == "ok"

    # Same source/target path must fail closed cleanly
    with pytest.raises(ValueError, match="must be distinct"):
        backup_sqlite_database(live_db, live_db)
