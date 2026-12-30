"""Phase 5.15.1 deterministic migration backup & cross-process concurrency suite.

Verifies exact pre-migration backup freshness, cryptographic state binding,
atomic manifests, cross-process locking, crash termination recovery, and
fail-closed behavior across 20 deterministic failure-injection scenarios using
strictly isolated tmp_path databases.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import subprocess  # noqa: S404
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from backend.app.approval import governance_store as gs_mod
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.core import db_maintenance as dm_mod
from backend.app.core import service_history as sh_mod
from backend.app.core.db_maintenance import (
    backup_sqlite_database,
    verify_sqlite_backup,
)

REPO_ROOT = str(Path(__file__).resolve().parents[2])


def _seed_pre_v5_db(
    db_file: Path,
    *,
    schema_version: int = 4,
    rows: list[tuple[int, str]] | None = None,
) -> None:
    """Create an isolated pre-v5 SQLite database with deterministic data."""
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) "
            "VALUES (?, ?, '2026-01-01T00:00:00+00:00')",
            (schema_version, f"governance_store_v{schema_version}"),
        )
        conn.execute(
            "CREATE TABLE legacy_data (id INTEGER PRIMARY KEY, note TEXT NOT NULL)"
        )
        for row_id, note in rows or [(1, "initial-state")]:
            conn.execute(
                "INSERT INTO legacy_data (id, note) VALUES (?, ?)",
                (row_id, note),
            )
        conn.commit()
    finally:
        conn.close()


def _max_schema_version(db_file: Path) -> int:
    conn = sqlite3.connect(str(db_file))
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _table_exists(db_file: Path, table_name: str) -> bool:
    conn = sqlite3.connect(str(db_file))
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_01_initial_backup_creation(tmp_path: Path) -> None:
    """Pre-v5 disk DB creates verified fresh backup with source metadata & migrates."""
    db_file = tmp_path / "initial.db"
    _seed_pre_v5_db(db_file)

    store = SqliteGovernanceStore(db_path=db_file)
    assert store.list_generation_results() == []
    assert _max_schema_version(db_file) == 5
    assert _table_exists(db_file, "generation_history")

    backups = list(tmp_path.glob("initial.db.pre-v5.*.bak"))
    assert len(backups) == 1
    info = verify_sqlite_backup(
        backups[0],
        require_manifest=True,
        expected_source_db=db_file,
        expected_schema_version=4,
    )
    assert info["integrity_check"] == "ok"
    assert info["manifest"]["source_schema_version"] == 4
    assert len(info["manifest"]["source_state_digest"]) == 64


def test_02_existing_stale_backup_ignored_and_fresh_created(tmp_path: Path) -> None:
    """Stale pre-v5 backup cannot satisfy migration; fresh backup is created."""
    db_file = tmp_path / "stale_case.db"
    _seed_pre_v5_db(db_file, rows=[(1, "old-row")])
    stale_bak = tmp_path / "stale_case.db.pre-v5.20260101T000000Z.bak"
    backup_sqlite_database(db_file, stale_bak, write_manifest=True)
    stale_bytes = stale_bak.read_bytes()

    # Mutate live DB after stale backup was taken
    conn = sqlite3.connect(str(db_file))
    conn.execute("INSERT INTO legacy_data (id, note) VALUES (2, 'new-live-row')")
    conn.commit()
    conn.close()

    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    backups = sorted(tmp_path.glob("stale_case.db.pre-v5.*.bak"))
    assert len(backups) == 2
    assert stale_bak.read_bytes() == stale_bytes

    fresh_bak = [b for b in backups if b != stale_bak][0]
    info = verify_sqlite_backup(fresh_bak, expected_source_db=db_file)
    assert info["table_counts"]["legacy_data"] == 2


def test_03_existing_valid_backup_for_exact_state_reused(tmp_path: Path) -> None:
    """Valid existing backup for exact live state is verified and reused cleanly."""
    db_file = tmp_path / "exact_reuse.db"
    _seed_pre_v5_db(db_file, rows=[(1, "exact-row")])
    exact_bak = tmp_path / "exact_reuse.db.pre-v5.20261230T000000Z.bak"
    backup_sqlite_database(db_file, exact_bak, write_manifest=True)

    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    backups = list(tmp_path.glob("exact_reuse.db.pre-v5.*.bak"))
    assert backups == [exact_bak]


def test_04_backup_checksum_mismatch_prevents_migration(tmp_path: Path) -> None:
    """Tampered current-state backup checksum fails closed and blocks Migration v5."""
    db_file = tmp_path / "bad_sha.db"
    _seed_pre_v5_db(db_file)
    cand_bak = tmp_path / "bad_sha.db.pre-v5.20261230T000000Z.bak"
    backup_sqlite_database(db_file, cand_bak, write_manifest=True)

    # Modify backup bytes while keeping manifest claiming current state digest
    raw = bytearray(cand_bak.read_bytes())
    raw[-1] ^= 0xFF
    cand_bak.write_bytes(bytes(raw))

    with pytest.raises(ValueError, match="checksum mismatch"):
        SqliteGovernanceStore(db_path=db_file)

    assert _max_schema_version(db_file) == 4
    assert not _table_exists(db_file, "generation_history")


def test_05_backup_sqlite_integrity_failure_prevents_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite PRAGMA integrity failure on backup blocks Migration v5 completely."""
    db_file = tmp_path / "corrupt_bak.db"
    _seed_pre_v5_db(db_file)

    def _corrupt_inspect(path: Path) -> tuple[str, dict[str, int], str, int]:
        _ = path
        return ("*** in database main *** corrupt btree", {}, "0" * 64, 4)

    monkeypatch.setattr(dm_mod, "_inspect_sqlite_file", _corrupt_inspect)
    with pytest.raises(RuntimeError, match="integrity check failed"):
        SqliteGovernanceStore(db_path=db_file)

    assert _max_schema_version(db_file) == 4
    assert not _table_exists(db_file, "generation_history")


def test_06_backup_creation_interrupted_prevents_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interruption while writing temp SQLite backup leaves no partial .bak & aborts."""
    db_file = tmp_path / "interrupted_bak.db"
    _seed_pre_v5_db(db_file)

    orig_backup = gs_mod.backup_sqlite_database

    def _boom_backup(*args: Any, **kwargs: Any) -> dict[str, Any]:
        _ = args, kwargs
        raise RuntimeError("Simulated crash mid-SQLite-backup")

    monkeypatch.setattr(gs_mod, "backup_sqlite_database", _boom_backup)
    with pytest.raises(RuntimeError, match="Simulated crash mid-SQLite-backup"):
        SqliteGovernanceStore(db_path=db_file)

    assert list(tmp_path.glob("interrupted_bak.db.pre-v5.*.bak")) == []
    assert _max_schema_version(db_file) == 4

    monkeypatch.setattr(gs_mod, "backup_sqlite_database", orig_backup)
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    assert len(list(tmp_path.glob("interrupted_bak.db.pre-v5.*.bak"))) == 1


def test_07_manifest_creation_interrupted_prevents_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash during manifest write cleans temps and blocks Migration v5."""
    db_file = tmp_path / "interrupted_mf.db"
    _seed_pre_v5_db(db_file)

    orig_fdopen = dm_mod.os.fdopen

    def _boom_manifest_fdopen(
        fd: int, mode: str = "r", *args: Any, **kwargs: Any
    ) -> Any:
        if "w" in mode:
            dm_mod.os.close(fd)
            raise OSError("Simulated manifest write interruption")
        return orig_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(dm_mod.os, "fdopen", _boom_manifest_fdopen)
    with pytest.raises(OSError, match="Simulated manifest write interruption"):
        SqliteGovernanceStore(db_path=db_file)

    assert list(tmp_path.glob("interrupted_mf.db.pre-v5.*.bak")) == []
    assert list(tmp_path.glob("*.tmp")) == []
    assert _max_schema_version(db_file) == 4

    monkeypatch.setattr(dm_mod.os, "fdopen", orig_fdopen)
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5


def test_08_migration_failure_after_partial_ddl_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure mid-v5-DDL rolls back atomically while keeping verified backup intact."""
    db_file = tmp_path / "ddl_rollback.db"
    _seed_pre_v5_db(db_file)

    def _failing_v5(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS generation_history "
            "(generation_id TEXT PRIMARY KEY)"
        )
        raise RuntimeError("Injected DDL failure")

    monkeypatch.setattr(gs_mod, "init_service_history_schema", _failing_v5)
    with pytest.raises(RuntimeError, match="Injected DDL failure"):
        SqliteGovernanceStore(db_path=db_file)

    assert _max_schema_version(db_file) == 4
    assert not _table_exists(db_file, "generation_history")
    backups = list(tmp_path.glob("ddl_rollback.db.pre-v5.*.bak"))
    assert len(backups) == 1
    assert (
        verify_sqlite_backup(backups[0], expected_source_db=db_file)["integrity_check"]
        == "ok"
    )


def test_09_migration_retry_after_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry after v5 rollback validates matching backup and completes Migration v5."""
    db_file = tmp_path / "retry_ok.db"
    _seed_pre_v5_db(db_file, rows=[(1, "keep-me")])

    orig_v5 = sh_mod.init_service_history_schema
    monkeypatch.setattr(
        gs_mod,
        "init_service_history_schema",
        lambda _c: (_ for _ in ()).throw(RuntimeError("First attempt boom")),
    )
    with pytest.raises(RuntimeError, match="First attempt boom"):
        SqliteGovernanceStore(db_path=db_file)

    monkeypatch.setattr(gs_mod, "init_service_history_schema", orig_v5)
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    assert _table_exists(db_file, "generation_history")
    conn = sqlite3.connect(str(db_file))
    row = conn.execute("SELECT note FROM legacy_data WHERE id=1").fetchone()
    conn.close()
    assert row == ("keep-me",)


def test_10_two_concurrent_migration_processes(tmp_path: Path) -> None:
    """Two simultaneous processes serialize migration and create 1 verified backup."""
    db_file = tmp_path / "concurrent.db"
    _seed_pre_v5_db(db_file, rows=[(1, "shared-initial")])
    barrier_file = tmp_path / "go.flag"

    child_code = f"""
import time
from pathlib import Path
from backend.app.approval.governance_store import SqliteGovernanceStore

go = Path({str(barrier_file)!r})
while not go.exists():
    time.sleep(0.01)

store = SqliteGovernanceStore(db_path=Path({str(db_file)!r}))
assert store.list_generation_results() == []
"""
    p1 = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", child_code], cwd=REPO_ROOT
    )
    p2 = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", child_code], cwd=REPO_ROOT
    )
    time.sleep(0.15)
    barrier_file.write_text("go", encoding="utf-8")
    rc1 = p1.wait(timeout=30)
    rc2 = p2.wait(timeout=30)
    assert rc1 == 0 and rc2 == 0
    assert _max_schema_version(db_file) == 5
    backups = list(tmp_path.glob("concurrent.db.pre-v5.*.bak"))
    assert len(backups) == 1
    assert (
        verify_sqlite_backup(backups[0], expected_source_db=db_file)["integrity_check"]
        == "ok"
    )


def test_11_process_termination_during_backup(tmp_path: Path) -> None:
    """Hard kill of child mid-backup leaves DB clean and allows dead-lock recovery."""
    db_file = tmp_path / "kill_backup.db"
    _seed_pre_v5_db(db_file)
    ready_file = tmp_path / "mid_backup.ready"

    kill_code = f"""
import time
from pathlib import Path
import backend.app.approval.governance_store as gs_mod

orig_bak = gs_mod.backup_sqlite_database
def _stall_bak(*args, **kwargs):
    Path({str(ready_file)!r}).write_text("stuck", encoding="utf-8")
    time.sleep(60)
gs_mod.backup_sqlite_database = _stall_bak
gs_mod.SqliteGovernanceStore(db_path=Path({str(db_file)!r}))
"""
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", kill_code], cwd=REPO_ROOT
    )
    deadline = time.monotonic() + 10.0
    while not ready_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready_file.exists()
    proc.kill()
    proc.wait(timeout=10)

    # Next process detects dead PID on .migration.lock immediately and completes cleanly
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    assert _table_exists(db_file, "generation_history")
    assert len(list(tmp_path.glob("kill_backup.db.pre-v5.*.bak"))) == 1


def test_12_process_termination_during_migration(tmp_path: Path) -> None:
    """Hard kill after partial DDL rolls back uncommitted tx and retries cleanly."""
    db_file = tmp_path / "kill_ddl.db"
    _seed_pre_v5_db(db_file)
    ready_file = tmp_path / "mid_ddl.ready"

    kill_code = f"""
import time
from pathlib import Path
import backend.app.approval.governance_store as gs_mod

def _stall_v5(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS generation_history "
        "(generation_id TEXT PRIMARY KEY)"
    )
    Path({str(ready_file)!r}).write_text("in_tx", encoding="utf-8")
    time.sleep(60)

gs_mod.init_service_history_schema = _stall_v5
gs_mod.SqliteGovernanceStore(db_path=Path({str(db_file)!r}))
"""
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", kill_code], cwd=REPO_ROOT
    )
    deadline = time.monotonic() + 10.0
    while not ready_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready_file.exists()
    proc.kill()
    proc.wait(timeout=10)

    # OS closing killed process rolled back partial DDL cleanly
    assert _max_schema_version(db_file) == 4
    assert not _table_exists(db_file, "generation_history")

    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    assert _table_exists(db_file, "generation_history")


def test_13_database_changes_between_migration_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutating DB after rollback invalidates old backup and creates a fresh one."""
    db_file = tmp_path / "db_changed.db"
    _seed_pre_v5_db(db_file, rows=[(1, "attempt-1")])

    orig_v5 = sh_mod.init_service_history_schema
    monkeypatch.setattr(
        gs_mod,
        "init_service_history_schema",
        lambda _c: (_ for _ in ()).throw(RuntimeError("Fail attempt 1")),
    )
    with pytest.raises(RuntimeError, match="Fail attempt 1"):
        SqliteGovernanceStore(db_path=db_file)

    first_backups = list(tmp_path.glob("db_changed.db.pre-v5.*.bak"))
    assert len(first_backups) == 1
    first_sha = _sha256_file(first_backups[0])

    # Modify live database between attempts
    conn = sqlite3.connect(str(db_file))
    conn.execute("INSERT INTO legacy_data (id, note) VALUES (2, 'attempt-2-new')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(gs_mod, "init_service_history_schema", orig_v5)
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5

    all_backups = sorted(tmp_path.glob("db_changed.db.pre-v5.*.bak"))
    assert len(all_backups) == 2
    assert _sha256_file(first_backups[0]) == first_sha
    second_bak = [b for b in all_backups if b != first_backups[0]][0]
    info2 = verify_sqlite_backup(second_bak, expected_source_db=db_file)
    assert info2["table_counts"]["legacy_data"] == 2


def test_14_multiple_old_backup_files_preserved_and_fresh_created(
    tmp_path: Path,
) -> None:
    """Multiple old/broken backup files never block or get deleted; fresh created."""
    db_file = tmp_path / "multi_old.db"
    _seed_pre_v5_db(db_file, rows=[(1, "current")])

    old_valid = tmp_path / "multi_old.db.pre-v5.20250101T000000Z.bak"
    backup_sqlite_database(db_file, old_valid, write_manifest=True)

    # Mutate live DB so old_valid is stale
    conn = sqlite3.connect(str(db_file))
    conn.execute("INSERT INTO legacy_data (id, note) VALUES (2, 'updated')")
    conn.commit()
    conn.close()

    old_empty = tmp_path / "multi_old.db.pre-v5.20250102T000000Z.bak"
    old_empty.write_bytes(b"")
    old_no_mf = tmp_path / "multi_old.db.pre-v5.20250103T000000Z.bak"
    old_no_mf.write_text("orphan", encoding="utf-8")

    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    all_baks = list(tmp_path.glob("multi_old.db.pre-v5.*.bak"))
    assert len(all_baks) == 4
    assert old_empty.read_bytes() == b""
    assert old_no_mf.read_text(encoding="utf-8") == "orphan"


def test_15_fresh_database_without_migration_history(tmp_path: Path) -> None:
    """Fresh non-existent DB initializes v5 cleanly without spurious pre-v5 backups."""
    db_file = tmp_path / "fresh_brand_new.db"
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    assert list(tmp_path.glob("fresh_brand_new.db.pre-v5.*.bak")) == []


def test_16_in_memory_database_behavior() -> None:
    """In-memory DB skips disk backup/lock files cleanly and initializes v5."""
    store = SqliteGovernanceStore(db_path=":memory:")
    assert store.list_generation_results() == []


def test_17_already_migrated_v5_database_no_extra_backup(tmp_path: Path) -> None:
    """Subsequent startup on an already-v5 disk DB creates zero new pre-v5 backups."""
    db_file = tmp_path / "already_v5.db"
    _seed_pre_v5_db(db_file)
    SqliteGovernanceStore(db_path=db_file)
    first = list(tmp_path.glob("already_v5.db.pre-v5.*.bak"))
    assert len(first) == 1

    SqliteGovernanceStore(db_path=db_file)
    second = list(tmp_path.glob("already_v5.db.pre-v5.*.bak"))
    assert second == first


def test_18_backup_destination_permission_failure_blocks_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PermissionError creating backup aborts Migration v5 fail-closed."""
    db_file = tmp_path / "perm_err.db"
    _seed_pre_v5_db(db_file)

    def _deny_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        _ = args, kwargs
        raise PermissionError("Permission denied writing backup destination")

    monkeypatch.setattr(dm_mod.tempfile, "mkstemp", _deny_mkstemp)
    with pytest.raises(PermissionError, match="Permission denied"):
        SqliteGovernanceStore(db_path=db_file)

    assert _max_schema_version(db_file) == 4
    assert not _table_exists(db_file, "generation_history")


def test_19_backup_destination_disk_space_failure_blocks_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ENOSPC during backup/manifest write cleans temps and prevents Migration v5."""
    db_file = tmp_path / "enospc.db"
    _seed_pre_v5_db(db_file)

    orig_fdopen = dm_mod.os.fdopen

    def _enospc_fdopen(fd: int, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "w" in mode:
            dm_mod.os.close(fd)
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(dm_mod.os, "fdopen", _enospc_fdopen)
    with pytest.raises(OSError, match="No space left on device"):
        SqliteGovernanceStore(db_path=db_file)

    assert list(tmp_path.glob("enospc.db.pre-v5.*.bak")) == []
    assert list(tmp_path.glob("*.tmp")) == []
    assert _max_schema_version(db_file) == 4


def test_20_existing_backups_never_deleted_or_overwritten(tmp_path: Path) -> None:
    """Pre-existing backups retain exact bytes and SHA-256 digests across migrations."""
    db_file = tmp_path / "never_overwrite.db"
    _seed_pre_v5_db(db_file, rows=[(1, "v1")])
    b1 = tmp_path / "never_overwrite.db.pre-v5.20260101T000000Z.bak"
    backup_sqlite_database(db_file, b1, write_manifest=True)
    b1_sha = _sha256_file(b1)
    b1_mf_sha = _sha256_file(Path(f"{b1}.sha256.json"))

    conn = sqlite3.connect(str(db_file))
    conn.execute("INSERT INTO legacy_data (id, note) VALUES (2, 'v2')")
    conn.commit()
    conn.close()

    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    all_baks = list(tmp_path.glob("never_overwrite.db.pre-v5.*.bak"))
    assert len(all_baks) == 2
    assert b1.is_file()
    assert _sha256_file(b1) == b1_sha
    assert _sha256_file(Path(f"{b1}.sha256.json")) == b1_mf_sha


def test_21_migration_lock_ttl_expiration_while_owner_alive(tmp_path: Path) -> None:
    """Live lock owner cannot have its lock stolen solely because TTL expires."""
    from backend.app.approval.exceptions import ApprovalError

    lock_path = tmp_path / "live.db.migration.lock"
    ready_file = tmp_path / "holder_ready.flag"
    release_file = tmp_path / "holder_release.flag"

    # Subprocess acquires lock with short 0.05s TTL, kills heartbeat, sleeps alive 1.2s
    holder_code = f"""
import json, os, time
from pathlib import Path
from backend.app.approval.governance_store import (
    _MigrationLockGuard,
    _process_start_token,
)

lp = Path({str(lock_path)!r})
guard = _MigrationLockGuard(
    lock_path=lp,
    owner_id="live-slow-owner",
    pid=os.getpid(),
    pid_start_token=_process_start_token(os.getpid()),
    lease_ttl_seconds=0.05,
)
lp.write_text(json.dumps(guard._build_payload(time.time() - 5.0)), encoding="utf-8")
Path({str(ready_file)!r}).write_text("held", encoding="utf-8")
while not Path({str(release_file)!r}).exists():
    time.sleep(0.02)
guard.release()
"""
    holder = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", holder_code], cwd=REPO_ROOT
    )
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()

        # Competing acquirer sees expired timestamp BUT live owner -> MUST NOT steal!
        with pytest.raises(ApprovalError, match="Timed out waiting for migration lock"):
            with gs_mod._cross_process_migration_lock(
                lock_path, timeout_seconds=0.35, lease_ttl_seconds=10.0
            ):
                pass
        assert json.loads(lock_path.read_text(encoding="utf-8"))["owner_id"] == (
            "live-slow-owner"
        )
    finally:
        release_file.write_text("done", encoding="utf-8")
        holder.wait(timeout=10)


def test_22_dead_owner_and_pid_reuse_lock_reclamation(tmp_path: Path) -> None:
    """Dead PID and OS PID-reuse token mismatch locks are reclaimed safely."""
    lock_path = tmp_path / "stale.db.migration.lock"
    # Case A: Dead/nonexistent PID
    lock_path.write_text(
        json.dumps(
            {
                "owner_id": "dead-proc",
                "pid": 99999999,
                "pid_start_token": 1,
                "expires_at": time.time() + 300.0,
            }
        ),
        encoding="utf-8",
    )
    with gs_mod._cross_process_migration_lock(lock_path, timeout_seconds=2.0) as g1:
        g1.assert_ownership()
        assert (
            json.loads(lock_path.read_text(encoding="utf-8"))["owner_id"] == g1.owner_id
        )

    # Case B: Current live PID present, but mismatched pid_start_token (PID reused)
    live_token = gs_mod._process_start_token(os.getpid())
    if live_token is not None:
        lock_path.write_text(
            json.dumps(
                {
                    "owner_id": "reused-pid-old-owner",
                    "pid": os.getpid(),
                    "pid_start_token": int(live_token) ^ 0xABCDEF,
                    "expires_at": time.time() + 300.0,
                }
            ),
            encoding="utf-8",
        )
        with gs_mod._cross_process_migration_lock(lock_path, timeout_seconds=2.0) as g2:
            g2.assert_ownership()
            assert (
                json.loads(lock_path.read_text(encoding="utf-8"))["owner_id"]
                == g2.owner_id
            )


def test_23_competing_stale_lock_reclamation(tmp_path: Path) -> None:
    """Four simultaneous processes racing to reclaim one dead lock stay serialized."""
    db_file = tmp_path / "race_reclaim.db"
    _seed_pre_v5_db(db_file)
    lock_path = tmp_path / "race_reclaim.db.migration.lock"
    lock_path.write_text(
        json.dumps(
            {
                "owner_id": "dead-initial",
                "pid": 99999998,
                "pid_start_token": 1,
                "expires_at": 1.0,
            }
        ),
        encoding="utf-8",
    )
    go_flag = tmp_path / "race_go.flag"
    child = f"""
import time
from pathlib import Path
from backend.app.approval.governance_store import SqliteGovernanceStore
while not Path({str(go_flag)!r}).exists():
    time.sleep(0.01)
SqliteGovernanceStore(db_path=Path({str(db_file)!r}))
"""
    procs = [
        subprocess.Popen([sys.executable, "-c", child], cwd=REPO_ROOT)  # noqa: S603
        for _ in range(4)
    ]
    time.sleep(0.15)
    go_flag.write_text("go", encoding="utf-8")
    for p in procs:
        assert p.wait(timeout=30) == 0
    assert _max_schema_version(db_file) == 5
    assert len(list(tmp_path.glob("race_reclaim.db.pre-v5.*.bak"))) == 1


def test_24_lock_release_ownership_protection_and_loss_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releasing or losing lock ownership never unlinks another owner or commits DDL."""
    from backend.app.approval.exceptions import ApprovalError

    lock_path = tmp_path / "owner_guard.db.migration.lock"
    other_payload = json.dumps({"owner_id": "other-active-owner", "pid": os.getpid()})
    lock_path.write_text(other_payload, encoding="utf-8")

    # Guard A must NOT remove lock owned by other-active-owner on release
    guard_a = gs_mod._MigrationLockGuard(
        lock_path=lock_path,
        owner_id="owner-a",
        pid=os.getpid(),
        pid_start_token=None,
        lease_ttl_seconds=60.0,
    )
    guard_a.release()
    assert lock_path.is_file()
    assert json.loads(lock_path.read_text(encoding="utf-8"))["owner_id"] == (
        "other-active-owner"
    )
    with pytest.raises(ApprovalError, match="Lost migration lock ownership"):
        guard_a.assert_ownership()

    # Corrupt lock file must ALSO prevent unlink by guard_a
    lock_path.write_text("{corrupt", encoding="utf-8")
    guard_a.release()
    assert lock_path.is_file()

    # Simulate losing lock mid-migration inside SqliteGovernanceStore -> aborts DDL
    db_file = tmp_path / "lost_lock.db"
    _seed_pre_v5_db(db_file)

    orig_apply = SqliteGovernanceStore._apply_schema_ddl

    def _steal_lock_then_ddl(
        self: SqliteGovernanceStore, conn: sqlite3.Connection
    ) -> None:
        lp = Path(f"{db_file}.migration.lock")
        lp.write_text(
            json.dumps({"owner_id": "usurper", "pid": 999999}), encoding="utf-8"
        )
        orig_apply(self, conn)

    monkeypatch.setattr(
        SqliteGovernanceStore, "_apply_schema_ddl", _steal_lock_then_ddl
    )
    with pytest.raises(ApprovalError, match="Lost migration lock ownership"):
        SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 4
    assert not _table_exists(db_file, "generation_history")


def test_25_long_running_backup_lock_heartbeat_renewal(tmp_path: Path) -> None:
    """Heartbeat thread extends expires_at and keeps lock healthy past initial TTL."""
    lock_path = tmp_path / "heartbeat.db.migration.lock"
    with gs_mod._cross_process_migration_lock(
        lock_path, timeout_seconds=5.0, lease_ttl_seconds=0.15
    ) as guard:
        first_exp = float(
            json.loads(lock_path.read_text(encoding="utf-8"))["expires_at"]
        )
        time.sleep(0.25)
        second = json.loads(lock_path.read_text(encoding="utf-8"))
        assert float(second["expires_at"]) > first_exp
        guard.assert_ownership()


def test_26_backup_swap_crash_before_backup_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure before os.replace(tmp_path, dest) leaves zero .bak and blocks v5."""
    db_file = tmp_path / "crash_before_bak.db"
    _seed_pre_v5_db(db_file)
    existing_old = tmp_path / "crash_before_bak.db.pre-v5.20250101T000000Z.bak"
    backup_sqlite_database(db_file, existing_old, write_manifest=True)
    # Mutate live DB so existing_old is stale
    c = sqlite3.connect(str(db_file))
    c.execute("INSERT INTO legacy_data (id, note) VALUES (2, 'newer')")
    c.commit()
    c.close()

    orig_replace = dm_mod.os.replace

    def _boom_before_bak(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if str(dst).endswith(".bak"):
            raise OSError("Simulated crash right before backup swap")
        orig_replace(src, dst)

    monkeypatch.setattr(dm_mod.os, "replace", _boom_before_bak)
    with pytest.raises(OSError, match="Simulated crash right before backup swap"):
        SqliteGovernanceStore(db_path=db_file)

    assert _max_schema_version(db_file) == 4
    assert list(tmp_path.glob("crash_before_bak.db.pre-v5.*.bak")) == [existing_old]

    monkeypatch.setattr(dm_mod.os, "replace", orig_replace)
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    assert len(list(tmp_path.glob("crash_before_bak.db.pre-v5.*.bak"))) == 2


def test_27_backup_swap_crash_after_backup_before_manifest_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash between .bak and .sha256.json swap fails closed & retries cleanly."""
    db_file = tmp_path / "crash_mid_pair.db"
    _seed_pre_v5_db(db_file)
    orig_replace = dm_mod.os.replace

    def _boom_on_manifest_swap(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if str(dst).endswith(".sha256.json"):
            raise OSError("Simulated crash between backup and manifest swap")
        orig_replace(src, dst)

    monkeypatch.setattr(dm_mod.os, "replace", _boom_on_manifest_swap)
    with pytest.raises(
        OSError, match="Simulated crash between backup and manifest swap"
    ):
        SqliteGovernanceStore(db_path=db_file)

    baks = list(tmp_path.glob("crash_mid_pair.db.pre-v5.*.bak"))
    assert len(baks) == 1
    assert _max_schema_version(db_file) == 4
    with pytest.raises(ValueError, match="Required backup manifest not found"):
        verify_sqlite_backup(baks[0], require_manifest=True)

    # Clear fault: manifestless half-pair is ignored/preserved; retry writes full pair!
    monkeypatch.setattr(dm_mod.os, "replace", orig_replace)
    SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 5
    all_baks = list(tmp_path.glob("crash_mid_pair.db.pre-v5.*.bak"))
    assert len(all_baks) == 2
    fresh = [b for b in all_baks if b != baks[0]][0]
    assert (
        verify_sqlite_backup(fresh, expected_source_db=db_file)["integrity_check"]
        == "ok"
    )


def test_28_backup_temp_cleanup_error_still_surfaces_primary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temp unlink OSError inside cleanup still surfaces primary failure cleanly."""
    db_file = tmp_path / "cleanup_err.db"
    _seed_pre_v5_db(db_file)

    monkeypatch.setattr(
        dm_mod,
        "_inspect_sqlite_file",
        lambda _p: (_ for _ in ()).throw(RuntimeError("Primary inspect failure")),
    )
    orig_unlink = Path.unlink

    def _boom_tmp_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".tmp"):
            raise PermissionError("Locked temp cleanup")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _boom_tmp_unlink)
    with pytest.raises(RuntimeError, match="Primary inspect failure"):
        SqliteGovernanceStore(db_path=db_file)
    assert _max_schema_version(db_file) == 4
