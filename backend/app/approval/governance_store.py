"""Durable SQLite persistence for approvals, audit chains, and release locks.

Provides restart-safe storage for approval requests, append-only SQLite
immutability-protected hash-chained audit events, and atomic database-backed
release reservations with dry-run isolation, repository scoping, idempotency
conflict detection, and stale IN_PROGRESS lease recovery.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from backend.app.approval.artifact_vault import (
    SqliteArtifactVault,
    resolve_vault_db_path,
)
from backend.app.approval.exceptions import (
    ApprovalError,
    ApprovalPolicyViolationError,
    ReleaseConflictError,
)
from backend.app.approval.models import ApprovalRequest
from backend.app.approval.release_models import ReleaseExecutionRecord
from backend.app.core.db_maintenance import (
    backup_sqlite_database,
    compute_sqlite_state_digest,
    verify_sqlite_backup,
)
from backend.app.core.service_history import (
    delete_execution_sync,
    delete_generation_sync,
    delete_repair_sync,
    delete_review_sync,
    get_execution_sync,
    get_generation_sync,
    get_repair_attempts_sync,
    get_repair_sync,
    get_review_sync,
    init_service_history_schema,
    list_executions_sync,
    list_generations_sync,
    list_repairs_sync,
    list_reviews_sync,
    prune_histories_sync,
    save_execution_sync,
    save_generation_sync,
    save_repair_sync,
    save_review_sync,
)

if TYPE_CHECKING:
    from backend.app.approval.audit import AuditEventRecord

_T = TypeVar("_T")
_STILL_ACTIVE_EXIT_CODE = 259
logger = logging.getLogger(__name__)


def _pid_is_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` appears alive."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return True
        kernel32 = windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return err == 5  # ERROR_ACCESS_DENIED -> exists under different token
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
                return False
            return int(exit_code.value) == _STILL_ACTIVE_EXIT_CODE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_start_token(pid: int) -> int | None:
    """Return OS process creation-time token to distinguish PID reuse."""
    if pid <= 0:
        return None
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            c_time = ctypes.wintypes.FILETIME()
            e_time = ctypes.wintypes.FILETIME()
            k_time = ctypes.wintypes.FILETIME()
            u_time = ctypes.wintypes.FILETIME()
            if (
                kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(c_time),
                    ctypes.byref(e_time),
                    ctypes.byref(k_time),
                    ctypes.byref(u_time),
                )
                == 0
            ):
                return None
            return int((c_time.dwHighDateTime << 32) | c_time.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = raw.rfind(")")
            if rparen != -1:
                fields = raw[rparen + 2 :].split()
                if len(fields) > 19:
                    return int(fields[19])
        except (OSError, ValueError):
            return None
    return None


def _read_lock_record(lock_path: Path) -> dict[str, Any] | None:
    try:
        raw_text = lock_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


class _MigrationLockGuard:
    """Active cross-process migration lease handle with renewal and assertions."""

    def __init__(
        self,
        *,
        lock_path: Path,
        owner_id: str,
        pid: int,
        pid_start_token: int | None,
        lease_ttl_seconds: float,
    ) -> None:
        self.lock_path = lock_path
        self.owner_id = owner_id
        self.pid = pid
        self.pid_start_token = pid_start_token
        self.lease_ttl_seconds = lease_ttl_seconds
        self._stop_event = threading.Event()
        self._io_lock = threading.Lock()
        self._lost_ownership = False

    def _build_payload(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        return {
            "owner_id": self.owner_id,
            "pid": self.pid,
            "pid_start_token": self.pid_start_token,
            "acquired_at": ts,
            "heartbeat_at": ts,
            "expires_at": ts + self.lease_ttl_seconds,
        }

    def assert_ownership(self) -> None:
        """Fail closed if this process no longer owns the migration lock file."""
        if self._lost_ownership:
            raise ApprovalError(
                f"Lost migration lock ownership for '{self.lock_path}'."
            )
        info = _read_lock_record(self.lock_path)
        if info is None or info.get("owner_id") != self.owner_id:
            self._lost_ownership = True
            raise ApprovalError(
                f"Lost migration lock ownership for '{self.lock_path}'."
            )

    def renew(self) -> bool:
        """Extend lock TTL atomically if still owned by this instance."""
        with self._io_lock:
            if self._stop_event.is_set() or self._lost_ownership:
                return False
            info = _read_lock_record(self.lock_path)
            if info is None or info.get("owner_id") != self.owner_id:
                self._lost_ownership = True
                return False
            now = time.time()
            payload = dict(info)
            payload["heartbeat_at"] = now
            payload["expires_at"] = now + self.lease_ttl_seconds
            tmp_path = self.lock_path.with_name(
                f".{self.lock_path.name}.renew.{uuid4().hex[:8]}.tmp"
            )
            try:
                tmp_path.write_text(json.dumps(payload), encoding="utf-8")
                # Double-check ownership immediately prior to atomic swap.
                latest = _read_lock_record(self.lock_path)
                if latest is None or latest.get("owner_id") != self.owner_id:
                    self._lost_ownership = True
                    return False
                os.replace(tmp_path, self.lock_path)
                return True
            except OSError:
                return False
            finally:
                with contextlib.suppress(OSError):
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)

    def start_heartbeat(self) -> threading.Thread:
        interval = max(0.02, min(5.0, self.lease_ttl_seconds / 3.0))

        def _beat() -> None:
            while not self._stop_event.wait(interval):
                if not self.renew():
                    break

        t = threading.Thread(target=_beat, name=f"af-mig-lock-{self.pid}", daemon=True)
        t.start()
        return t

    def release(self) -> None:
        self._stop_event.set()
        with self._io_lock:
            try:
                info = _read_lock_record(self.lock_path)
                if info is not None and info.get("owner_id") == self.owner_id:
                    self.lock_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "Unable to unlink migration lock '%s': %s", self.lock_path, exc
                )


def _owner_is_definitely_dead(info: dict[str, Any]) -> bool:
    """Return True only when the lock holder process exited or PID was reused."""
    holder_pid = info.get("pid")
    if not isinstance(holder_pid, int):
        return False
    if not _pid_is_alive(holder_pid):
        return True
    lock_token = info.get("pid_start_token")
    if lock_token is not None:
        live_token = _process_start_token(holder_pid)
        if live_token is not None and int(live_token) != int(lock_token):
            return True
    return False


def _try_serialized_stale_reclaim(
    lock_path: Path,
    *,
    expected_stale_owner: str | None,
    stale_corrupt: bool,
    new_payload_bytes: bytes,
) -> bool:
    """Safely reclaim a confirmed dead/corrupt lock inside a short meta-lock."""
    reclaim_path = lock_path.with_name(f"{lock_path.name}.reclaim.lock")
    try:
        rfd = os.open(str(reclaim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(rfd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(rfd)
    except FileExistsError:
        with contextlib.suppress(FileNotFoundError, OSError):
            if time.time() - reclaim_path.stat().st_mtime > 5.0:
                reclaim_path.unlink(missing_ok=True)
        return False

    try:
        current = _read_lock_record(lock_path)
        if current is None:
            if not stale_corrupt and lock_path.exists():
                return False
            if lock_path.exists():
                lock_path.unlink(missing_ok=True)
        else:
            if current.get("owner_id") != expected_stale_owner:
                return False
            if not _owner_is_definitely_dead(current):
                return False
            lock_path.unlink(missing_ok=True)

        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, new_payload_bytes)
            with contextlib.suppress(OSError):
                os.fsync(fd)
        finally:
            os.close(fd)
        return True
    except (FileExistsError, OSError):
        return False
    finally:
        with contextlib.suppress(OSError):
            reclaim_path.unlink(missing_ok=True)


@contextmanager
def _cross_process_migration_lock(
    lock_path: Path,
    *,
    timeout_seconds: float = 60.0,
    lease_ttl_seconds: float = 120.0,
) -> Iterator[_MigrationLockGuard]:
    """Serialize database initialization/migrations across independent OS processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    pid_start_token = _process_start_token(pid)
    owner_id = f"{pid}-{uuid4().hex}"
    guard = _MigrationLockGuard(
        lock_path=lock_path,
        owner_id=owner_id,
        pid=pid,
        pid_start_token=pid_start_token,
        lease_ttl_seconds=lease_ttl_seconds,
    )
    deadline = time.monotonic() + timeout_seconds

    while True:
        payload_bytes = json.dumps(guard._build_payload()).encode("utf-8")
        try:
            fd = os.open(
                str(lock_path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            try:
                os.write(fd, payload_bytes)
                with contextlib.suppress(OSError):
                    os.fsync(fd)
            finally:
                os.close(fd)
            break
        except FileExistsError:
            info = _read_lock_record(lock_path)
            reclaimed = False
            if info is not None:
                if _owner_is_definitely_dead(info):
                    reclaimed = _try_serialized_stale_reclaim(
                        lock_path,
                        expected_stale_owner=str(info.get("owner_id")),
                        stale_corrupt=False,
                        new_payload_bytes=payload_bytes,
                    )
            else:
                with contextlib.suppress(FileNotFoundError, OSError):
                    if time.time() - lock_path.stat().st_mtime > 2.0:
                        reclaimed = _try_serialized_stale_reclaim(
                            lock_path,
                            expected_stale_owner=None,
                            stale_corrupt=True,
                            new_payload_bytes=payload_bytes,
                        )

            if reclaimed:
                break

            if time.monotonic() >= deadline:
                raise ApprovalError(
                    f"Timed out waiting for migration lock '{lock_path}'."
                ) from None
            time.sleep(0.025)

    hb_thread = guard.start_heartbeat()
    try:
        yield guard
    finally:
        guard.release()
        hb_thread.join(timeout=1.0)


class ReleaseReservationStatus(StrEnum):
    """Outcome of attempting to reserve a release execution slot."""

    RESERVED = "reserved"
    REPLAY = "replay"


@dataclass(frozen=True)
class ReleaseReservation:
    """Atomic lease handle or validated idempotent replay record."""

    status: ReleaseReservationStatus
    release_id: str
    lease_owner: str
    release_branch: str | None = None
    is_recovery: bool = False
    existing_result: ReleaseExecutionRecord | None = None


class SqliteGovernanceStore:
    """SQLite-backed storage for governance state and release serialization.

    Threat boundary note: SQLite BEFORE UPDATE / BEFORE DELETE triggers enforce
    application- and SQL-level immutability on binding columns, but cannot
    prevent tampering by an attacker who already holds unrestricted OS file or
    database-owner privileges (out-of-band DB-owner threat).
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        vault: SqliteArtifactVault | None = None,
        lease_ttl_seconds: float = 300.0,
    ) -> None:
        self._lease_ttl_seconds = lease_ttl_seconds
        if vault is not None:
            self._db_target = vault.db_target
            mem_handle = vault.shared_memory_handle()
            if mem_handle is not None:
                self._mem_conn: sqlite3.Connection | None = mem_handle[0]
                self._lock = mem_handle[1]
                self._is_memory = True
            else:
                self._mem_conn = None
                self._lock = threading.Lock()
                self._is_memory = False
        else:
            self._db_target = resolve_vault_db_path(db_path)
            self._is_memory = self._db_target == ":memory:"
            self._lock = threading.Lock()
            self._mem_conn = (
                sqlite3.connect(":memory:", check_same_thread=False)
                if self._is_memory
                else None
            )
            if self._mem_conn is not None:
                self._mem_conn.row_factory = sqlite3.Row

        if not self._is_memory:
            db_path_obj = Path(self._db_target)
            db_path_obj.parent.mkdir(parents=True, exist_ok=True)
            lock_file = Path(f"{db_path_obj}.migration.lock")
            with _cross_process_migration_lock(lock_file) as lock_guard:
                conn = self._connect()
                try:
                    self._init_schema(conn, lock_guard=lock_guard)
                finally:
                    conn.close()
        else:
            conn = self._connect()
            self._init_schema(conn)

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                raise ApprovalError(
                    "In-memory SQLite governance store not initialized."
                )
            return self._mem_conn
        conn = sqlite3.connect(self._db_target, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        for attempt in range(5):
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure_v5_pre_upgrade_backup(self, conn: sqlite3.Connection) -> Path | None:
        """Guarantee a verified fresh backup matching exact pre-v5 DB state."""
        if self._is_memory:
            return None
        db_file = Path(self._db_target).resolve()
        if not db_file.is_file():
            return None
        has_migrations = conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'schema_migrations'
            """
        ).fetchone()
        if has_migrations is None:
            return None
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS max_ver FROM schema_migrations"
        ).fetchone()
        max_ver = int(row["max_ver"]) if row is not None else 0
        if max_ver <= 0 or max_ver >= 5:
            return None

        current_state_digest, _ = compute_sqlite_state_digest(conn)

        candidates = sorted(
            db_file.parent.glob(f"{db_file.name}.pre-v5.*.bak"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for cand in candidates:
            manifest_path = Path(f"{cand}.sha256.json")
            if not manifest_path.is_file():
                continue
            try:
                mf = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(mf, dict):
                continue
            if (
                mf.get("source_db") == str(db_file)
                and mf.get("source_schema_version") == max_ver
                and mf.get("source_state_digest") == current_state_digest
            ):
                # Existing backup claims exact current state; verify fail-closed.
                verify_sqlite_backup(
                    cand,
                    require_manifest=True,
                    expected_source_db=db_file,
                    expected_schema_version=max_ver,
                    expected_state_digest=current_state_digest,
                )
                return cand

        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_path = (
            db_file.parent
            / f"{db_file.name}.pre-v5.{ts}_{os.getpid()}_{uuid4().hex[:8]}.bak"
        )
        backup_sqlite_database(
            db_file,
            backup_path,
            write_manifest=True,
            expected_state_digest=current_state_digest,
        )
        verify_sqlite_backup(
            backup_path,
            require_manifest=True,
            expected_source_db=db_file,
            expected_schema_version=max_ver,
            expected_state_digest=current_state_digest,
        )
        return backup_path

    def _init_schema(
        self,
        conn: sqlite3.Connection,
        *,
        lock_guard: _MigrationLockGuard | None = None,
    ) -> None:
        with self._lock:
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if lock_guard is not None:
                    lock_guard.assert_ownership()
                self._ensure_v5_pre_upgrade_backup(conn)
                if lock_guard is not None:
                    lock_guard.assert_ownership()
                self._apply_schema_ddl(conn)
                if lock_guard is not None:
                    lock_guard.assert_ownership()
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def _apply_schema_ddl(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approval_requests (
                approval_id TEXT PRIMARY KEY,
                repository_id TEXT NOT NULL,
                release_candidate_id TEXT NOT NULL,
                status TEXT NOT NULL,
                patch_hash TEXT NOT NULL,
                artifact_id TEXT,
                binding_seal TEXT NOT NULL,
                request_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_approval_requests_repo_cand
            ON approval_requests (repository_id, release_candidate_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approval_audit_events (
                row_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                approval_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                previous_event_hash TEXT NOT NULL,
                event_hash TEXT NOT NULL,
                record_json TEXT NOT NULL,
                UNIQUE (approval_id, sequence)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_audit_events_approval
            ON approval_audit_events (approval_id, row_seq)
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_events_immutable_update
            BEFORE UPDATE ON approval_audit_events
            BEGIN
                SELECT RAISE(ABORT, 'approval_audit_events are append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_events_immutable_delete
            BEFORE DELETE ON approval_audit_events
            BEGIN
                SELECT RAISE(ABORT, 'approval_audit_events are append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS release_executions (
                release_id TEXT PRIMARY KEY,
                repository_id TEXT NOT NULL,
                approval_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                dry_run INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
                patch_hash TEXT NOT NULL,
                artifact_id TEXT,
                idempotency_key TEXT,
                release_branch TEXT,
                status TEXT NOT NULL CHECK (
                    status IN ('IN_PROGRESS', 'SUCCEEDED', 'FAILED')
                ),
                lease_owner TEXT NOT NULL,
                lease_expires_at TEXT NOT NULL,
                result_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_release_live_approval_scope
            ON release_executions (dry_run, repository_id, approval_id)
            WHERE dry_run = 0
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_release_idempotency_scope
            ON release_executions (dry_run, repository_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_migrations (version, name, applied_at)
            VALUES (2, 'governance_store_v2', ?)
            """,
            (datetime.now(UTC).isoformat(),),
        )
        # Migration v3: approval binding immutability triggers & release_branch
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(release_executions)").fetchall()
        }
        if "release_branch" not in cols:
            conn.execute(
                "ALTER TABLE release_executions ADD COLUMN release_branch TEXT"
            )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_approval_requests_immutable_binding
            BEFORE UPDATE ON approval_requests
            WHEN
                NEW.approval_id != OLD.approval_id
                OR NEW.repository_id != OLD.repository_id
                OR NEW.release_candidate_id != OLD.release_candidate_id
                OR LOWER(NEW.patch_hash) != LOWER(OLD.patch_hash)
                OR IFNULL(NEW.artifact_id, '') != IFNULL(OLD.artifact_id, '')
                OR LOWER(NEW.binding_seal) != LOWER(OLD.binding_seal)
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'Immutable approval binding columns cannot be modified'
                );
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_approval_requests_no_delete
            BEFORE DELETE ON approval_requests
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'approval_requests cannot be deleted once persisted'
                );
            END
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_migrations (version, name, applied_at)
            VALUES (3, 'governance_store_v3_immutability_and_recovery', ?)
            """,
            (datetime.now(UTC).isoformat(),),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS resource_ownership (
                resource_type TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                repository_ref TEXT NOT NULL,
                secondary_repo_ref TEXT,
                owner_actor_id TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (resource_type, resource_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_resource_ownership_repo
            ON resource_ownership (repository_ref, resource_type)
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_migrations (version, name, applied_at)
            VALUES (4, 'governance_store_v4_resource_ownership', ?)
            """,
            (datetime.now(UTC).isoformat(),),
        )
        init_service_history_schema(conn)

    # ------------------------------------------------------------------
    # Approval request persistence
    # ------------------------------------------------------------------

    def save_request(
        self,
        request: ApprovalRequest,
        *,
        expected_updated_at: str | None = None,
    ) -> None:
        """Persist or update an approval request atomically."""
        binding_seal = (
            request.binding_seal or request.artifact_binding.compute_binding_seal()
        )
        payload = request.model_dump(mode="json")
        request_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)

        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        """
                        SELECT patch_hash, artifact_id, binding_seal, updated_at
                        FROM approval_requests
                        WHERE approval_id = ?
                        """,
                        (request.approval_id,),
                    ).fetchone()
                    if existing is not None:
                        if (
                            str(existing["patch_hash"]).lower()
                            != request.artifact_binding.patch_hash.lower()
                            or str(existing["binding_seal"]).lower()
                            != binding_seal.lower()
                        ):
                            raise ApprovalError(
                                f"Post-creation mutation of artifact binding detected "
                                f"for approval '{request.approval_id}'."
                            )
                        if (
                            expected_updated_at is not None
                            and str(existing["updated_at"]) != expected_updated_at
                        ):
                            raise ApprovalPolicyViolationError(
                                f"Concurrent update conflict for approval "
                                f"'{request.approval_id}': expected updated_at "
                                f"'{expected_updated_at}', found "
                                f"'{existing['updated_at']}'."
                            )

                    conn.execute(
                        """
                        INSERT INTO approval_requests (
                            approval_id,
                            repository_id,
                            release_candidate_id,
                            status,
                            patch_hash,
                            artifact_id,
                            binding_seal,
                            request_json,
                            created_at,
                            updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(approval_id) DO UPDATE SET
                            status = excluded.status,
                            request_json = excluded.request_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            request.approval_id,
                            request.repository_id,
                            request.release_candidate_id,
                            request.status.value,
                            request.artifact_binding.patch_hash,
                            request.artifact_binding.artifact_id,
                            binding_seal,
                            request_json,
                            request.created_at,
                            request.updated_at,
                        ),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

    @staticmethod
    def _validate_and_decode_request(row: sqlite3.Row) -> ApprovalRequest:
        """Deserialize and verify cryptographic binding seal & columns for a row."""
        approval_id = str(row["approval_id"])
        try:
            req = ApprovalRequest.model_validate_json(str(row["request_json"]))
        except Exception as exc:
            raise ApprovalError(
                f"Stored approval '{approval_id}' is malformed or corrupted."
            ) from exc

        if (
            req.approval_id != approval_id
            or req.repository_id != str(row["repository_id"])
            or req.release_candidate_id != str(row["release_candidate_id"])
            or req.artifact_binding.patch_hash.lower() != str(row["patch_hash"]).lower()
            or req.artifact_binding.artifact_id != row["artifact_id"]
            or (req.binding_seal or "").lower() != str(row["binding_seal"]).lower()
            or not req.verify_binding_seal()
        ):
            raise ApprovalError(
                f"Stored approval '{approval_id}' failed cryptographic binding "
                "integrity verification."
            )
        return req

    def get_request(self, approval_id: str) -> ApprovalRequest | None:
        """Load and verify an approval request from SQLite if present."""
        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    """
                    SELECT approval_id,
                           repository_id,
                           release_candidate_id,
                           patch_hash,
                           artifact_id,
                           binding_seal,
                           request_json
                    FROM approval_requests
                    WHERE approval_id = ?
                    """,
                    (approval_id.strip(),),
                ).fetchone()
        finally:
            if not self._is_memory:
                conn.close()

        if row is None:
            return None
        return self._validate_and_decode_request(row)

    def list_requests(self) -> list[ApprovalRequest]:
        """Return all persisted approval requests after verifying every binding seal."""
        conn = self._connect()
        try:
            with self._lock:
                rows = conn.execute(
                    """
                    SELECT approval_id,
                           repository_id,
                           release_candidate_id,
                           patch_hash,
                           artifact_id,
                           binding_seal,
                           request_json
                    FROM approval_requests
                    ORDER BY created_at ASC
                    """
                ).fetchall()
        finally:
            if not self._is_memory:
                conn.close()
        return [self._validate_and_decode_request(r) for r in rows]

    # ------------------------------------------------------------------
    # Audit event persistence
    # ------------------------------------------------------------------

    def append_audit_event(self, event: AuditEventRecord) -> None:
        """Append an immutable AuditEventRecord if not already recorded."""
        record_json = json.dumps(
            event.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=True
        )
        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO approval_audit_events (
                            event_id,
                            approval_id,
                            sequence,
                            actor_id,
                            action,
                            timestamp,
                            previous_event_hash,
                            event_hash,
                            record_json
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event.event_id,
                            event.approval_id,
                            event.sequence,
                            event.actor_id,
                            event.action,
                            event.timestamp,
                            event.previous_event_hash,
                            event.event_hash,
                            record_json,
                        ),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

    def load_audit_events(
        self, approval_id: str | None = None
    ) -> list[AuditEventRecord]:
        """Load persisted audit event records in exact append order."""
        from backend.app.approval.audit import AuditEventRecord

        conn = self._connect()
        try:
            with self._lock:
                if approval_id is not None:
                    rows = conn.execute(
                        """
                        SELECT record_json
                        FROM approval_audit_events
                        WHERE approval_id = ?
                        ORDER BY sequence ASC, row_seq ASC
                        """,
                        (approval_id,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT record_json
                        FROM approval_audit_events
                        ORDER BY row_seq ASC
                        """
                    ).fetchall()
        finally:
            if not self._is_memory:
                conn.close()

        return [
            AuditEventRecord.model_validate_json(str(r["record_json"])) for r in rows
        ]

    # ------------------------------------------------------------------
    # Atomic release reservations, idempotency & stale lease recovery
    # ------------------------------------------------------------------

    def reserve_release(
        self,
        *,
        repository_id: str,
        approval_id: str,
        candidate_id: str,
        dry_run: bool,
        patch_hash: str,
        artifact_id: str | None,
        idempotency_key: str | None,
        release_branch: str | None = None,
        lease_ttl_seconds: float | None = None,
    ) -> ReleaseReservation:
        """Atomically acquire a release execution lease or detect replay/conflict."""
        clean_repo = repository_id.strip()
        clean_approval = approval_id.strip()
        clean_cand = candidate_id.strip()
        clean_hash = patch_hash.strip().lower()
        clean_key = idempotency_key.strip() if idempotency_key else None
        dry_flag = 1 if dry_run else 0
        now = datetime.now(UTC)
        now_iso = now.isoformat()
        ttl = (
            lease_ttl_seconds
            if lease_ttl_seconds is not None
            else self._lease_ttl_seconds
        )
        lease_expires_iso = (now + timedelta(seconds=ttl)).isoformat()
        release_id = f"rel-{uuid4().hex[:12]}"
        lease_owner = f"lease-{uuid4().hex}"

        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    # 1. Check idempotency_key scope within (dry_run, repository_id)
                    if clean_key is not None:
                        key_row = conn.execute(
                            """
                            SELECT * FROM release_executions
                            WHERE dry_run = ?
                              AND repository_id = ?
                              AND idempotency_key = ?
                            """,
                            (dry_flag, clean_repo, clean_key),
                        ).fetchone()
                        if key_row is not None:
                            if (
                                str(key_row["patch_hash"]).lower() != clean_hash
                                or str(key_row["approval_id"]) != clean_approval
                            ):
                                raise ReleaseConflictError(
                                    f"Idempotency key '{clean_key}' is already bound "
                                    "to a different approval or patch hash."
                                )
                            return self._handle_existing_row(
                                conn=conn,
                                row=key_row,
                                now=now,
                                now_iso=now_iso,
                                new_release_id=release_id,
                                new_lease_owner=lease_owner,
                                new_lease_expires_iso=lease_expires_iso,
                                new_artifact_id=artifact_id,
                                new_release_branch=release_branch,
                            )

                    # 2. Live releases: block duplicates per (repo, approval)
                    if not dry_run:
                        live_row = conn.execute(
                            """
                            SELECT * FROM release_executions
                            WHERE dry_run = 0
                              AND repository_id = ?
                              AND approval_id = ?
                            """,
                            (clean_repo, clean_approval),
                        ).fetchone()
                        if live_row is not None:
                            if str(live_row["patch_hash"]).lower() != clean_hash:
                                raise ReleaseConflictError(
                                    f"Existing release for approval '{clean_approval}' "
                                    "is bound to a different patch hash."
                                )
                            return self._handle_existing_row(
                                conn=conn,
                                row=live_row,
                                now=now,
                                now_iso=now_iso,
                                new_release_id=release_id,
                                new_lease_owner=lease_owner,
                                new_lease_expires_iso=lease_expires_iso,
                                new_artifact_id=artifact_id,
                                new_release_branch=release_branch,
                            )
                    else:
                        # For dry runs without a key, reject concurrent dry run
                        active_dry = conn.execute(
                            """
                            SELECT * FROM release_executions
                            WHERE dry_run = 1
                              AND repository_id = ?
                              AND approval_id = ?
                              AND status = 'IN_PROGRESS'
                            ORDER BY created_at DESC
                            LIMIT 1
                            """,
                            (clean_repo, clean_approval),
                        ).fetchone()
                        if active_dry is not None:
                            exp_dt = datetime.fromisoformat(
                                str(active_dry["lease_expires_at"])
                            )
                            if now < exp_dt:
                                raise ReleaseConflictError(
                                    f"Concurrent dry-run release already in progress "
                                    f"for approval '{clean_approval}'."
                                )

                    # 3. Insert brand new IN_PROGRESS reservation
                    conn.execute(
                        """
                        INSERT INTO release_executions (
                            release_id,
                            repository_id,
                            approval_id,
                            candidate_id,
                            dry_run,
                            patch_hash,
                            artifact_id,
                            idempotency_key,
                            release_branch,
                            status,
                            lease_owner,
                            lease_expires_at,
                            result_json,
                            error_message,
                            created_at,
                            updated_at
                        )
                        VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            'IN_PROGRESS', ?, ?, NULL, NULL, ?, ?
                        )
                        """,
                        (
                            release_id,
                            clean_repo,
                            clean_approval,
                            clean_cand,
                            dry_flag,
                            clean_hash,
                            artifact_id,
                            clean_key,
                            release_branch,
                            lease_owner,
                            lease_expires_iso,
                            now_iso,
                            now_iso,
                        ),
                    )
                    conn.commit()
                    return ReleaseReservation(
                        status=ReleaseReservationStatus.RESERVED,
                        release_id=release_id,
                        lease_owner=lease_owner,
                        release_branch=release_branch,
                        is_recovery=False,
                    )
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

    def _handle_existing_row(
        self,
        *,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        now: datetime,
        now_iso: str,
        new_release_id: str,
        new_lease_owner: str,
        new_lease_expires_iso: str,
        new_artifact_id: str | None,
        new_release_branch: str | None = None,
    ) -> ReleaseReservation:
        row_status = str(row["status"])
        existing_release_id = str(row["release_id"])
        existing_branch = row["release_branch"]
        effective_branch = (
            str(existing_branch) if existing_branch else new_release_branch
        )

        if row_status == "SUCCEEDED":
            result_json = row["result_json"]
            if not result_json:
                raise ReleaseConflictError(
                    f"Release '{existing_release_id}' succeeded without stored result."
                )
            conn.rollback()
            return ReleaseReservation(
                status=ReleaseReservationStatus.REPLAY,
                release_id=existing_release_id,
                lease_owner=str(row["lease_owner"]),
                release_branch=effective_branch,
                is_recovery=False,
                existing_result=ReleaseExecutionRecord.model_validate_json(
                    str(result_json)
                ),
            )

        if row_status == "IN_PROGRESS":
            exp_dt = datetime.fromisoformat(str(row["lease_expires_at"]))
            if now < exp_dt:
                raise ReleaseConflictError(
                    f"Concurrent release '{existing_release_id}' already in progress."
                )

        # Stale IN_PROGRESS lease recovery or retry after FAILED
        conn.execute(
            """
            UPDATE release_executions
            SET release_id = ?,
                artifact_id = COALESCE(?, artifact_id),
                release_branch = COALESCE(release_branch, ?),
                status = 'IN_PROGRESS',
                lease_owner = ?,
                lease_expires_at = ?,
                result_json = NULL,
                error_message = NULL,
                updated_at = ?
            WHERE release_id = ?
            """,
            (
                new_release_id,
                new_artifact_id,
                new_release_branch,
                new_lease_owner,
                new_lease_expires_iso,
                now_iso,
                existing_release_id,
            ),
        )
        conn.commit()
        return ReleaseReservation(
            status=ReleaseReservationStatus.RESERVED,
            release_id=new_release_id,
            lease_owner=new_lease_owner,
            release_branch=effective_branch,
            is_recovery=True,
        )

    def complete_release(
        self,
        *,
        release_id: str,
        lease_owner: str,
        result: ReleaseExecutionRecord,
    ) -> None:
        """Finalize a reserved release execution as SUCCEEDED."""
        now_iso = datetime.now(UTC).isoformat()
        result_json = json.dumps(
            result.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=True
        )
        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        UPDATE release_executions
                        SET status = 'SUCCEEDED',
                            result_json = ?,
                            error_message = NULL,
                            updated_at = ?
                        WHERE release_id = ?
                          AND lease_owner = ?
                          AND status = 'IN_PROGRESS'
                        """,
                        (result_json, now_iso, release_id, lease_owner),
                    )
                    if cur.rowcount != 1:
                        raise ReleaseConflictError(
                            f"Lost release lease for '{release_id}' before completion."
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

    def fail_release(
        self,
        *,
        release_id: str,
        lease_owner: str,
        error_message: str,
        failed_record: ReleaseExecutionRecord | None = None,
    ) -> None:
        """Mark a reserved release execution as FAILED and persist record JSON."""
        now_iso = datetime.now(UTC).isoformat()
        result_json = (
            json.dumps(
                failed_record.model_dump(mode="json"),
                separators=(",", ":"),
                ensure_ascii=True,
            )
            if failed_record is not None
            else None
        )
        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE release_executions
                        SET status = 'FAILED',
                            result_json = COALESCE(?, result_json),
                            error_message = ?,
                            updated_at = ?
                        WHERE release_id = ? AND lease_owner = ?
                        """,
                        (
                            result_json,
                            error_message[:500],
                            now_iso,
                            release_id,
                            lease_owner,
                        ),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

    def get_release_record(self, release_id: str) -> ReleaseExecutionRecord | None:
        """Load a persisted release record (SUCCEEDED or FAILED) by release_id."""
        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    """
                    SELECT result_json FROM release_executions
                    WHERE release_id = ? AND result_json IS NOT NULL
                    """,
                    (release_id,),
                ).fetchone()
        finally:
            if not self._is_memory:
                conn.close()
        if row is None or not row["result_json"]:
            return None
        return ReleaseExecutionRecord.model_validate_json(str(row["result_json"]))

    def list_release_records(self) -> list[ReleaseExecutionRecord]:
        """List all persisted release records that have stored results."""
        conn = self._connect()
        try:
            with self._lock:
                rows = conn.execute(
                    """
                    SELECT result_json FROM release_executions
                    WHERE result_json IS NOT NULL
                    ORDER BY created_at ASC
                    """
                ).fetchall()
        finally:
            if not self._is_memory:
                conn.close()
        return [
            ReleaseExecutionRecord.model_validate_json(str(r["result_json"]))
            for r in rows
        ]

    def list_release_patch_hashes(self) -> set[str]:
        """Return lowercase SHA-256 patch hashes referenced by release records."""
        conn = self._connect()
        try:
            with self._lock:
                rows = conn.execute(
                    """
                    SELECT DISTINCT LOWER(patch_hash) AS ph
                    FROM release_executions
                    WHERE patch_hash IS NOT NULL AND patch_hash != ''
                    """
                ).fetchall()
        finally:
            if not self._is_memory:
                conn.close()
        return {str(r["ph"]) for r in rows if r["ph"]}

    # ------------------------------------------------------------------
    # Persistent cross-worker resource ownership tracking
    # ------------------------------------------------------------------

    def record_resource_ownership(
        self,
        *,
        resource_type: str,
        resource_id: str,
        repository_ref: str,
        secondary_repo_ref: str | None = None,
        owner_actor_id: str | None = None,
    ) -> None:
        """Persist immutable resource -> repository ownership mapping in SQLite."""
        clean_type = resource_type.strip().lower()
        clean_id = resource_id.strip()
        clean_repo = repository_ref.strip()
        clean_sec = secondary_repo_ref.strip() if secondary_repo_ref else None
        if not clean_type or not clean_id or not clean_repo:
            raise ApprovalError(
                "resource_type, resource_id, and repository_ref are required."
            )
        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            with self._lock:
                if conn.in_transaction:
                    conn.commit()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        """
                        SELECT repository_ref, secondary_repo_ref
                        FROM resource_ownership
                        WHERE resource_type = ? AND resource_id = ?
                        """,
                        (clean_type, clean_id),
                    ).fetchone()
                    if existing is not None:
                        if str(existing["repository_ref"]) != clean_repo or (
                            clean_sec is not None
                            and existing["secondary_repo_ref"] not in (None, clean_sec)
                        ):
                            raise ApprovalError(
                                f"Resource ownership collision for "
                                f"'{clean_type}:{clean_id}'."
                            )
                        conn.commit()
                        return

                    conn.execute(
                        """
                        INSERT INTO resource_ownership (
                            resource_type,
                            resource_id,
                            repository_ref,
                            secondary_repo_ref,
                            owner_actor_id,
                            created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_type,
                            clean_id,
                            clean_repo,
                            clean_sec,
                            owner_actor_id,
                            now_iso,
                        ),
                    )
                    conn.commit()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

    def get_resource_ownership(
        self,
        resource_type: str,
        resource_id: str,
    ) -> tuple[str, str | None] | None:
        """Retrieve persisted (repository_ref, secondary_repo_ref) if registered."""
        clean_type = resource_type.strip().lower()
        clean_id = resource_id.strip()
        if not clean_type or not clean_id:
            return None
        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    """
                    SELECT repository_ref, secondary_repo_ref
                    FROM resource_ownership
                    WHERE resource_type = ? AND resource_id = ?
                    """,
                    (clean_type, clean_id),
                ).fetchone()
        finally:
            if not self._is_memory:
                conn.close()
        if row is None:
            return None
        sec = (
            str(row["secondary_repo_ref"])
            if row["secondary_repo_ref"] is not None
            else None
        )
        return str(row["repository_ref"]), sec

    # ------------------------------------------------------------------
    # Durable generation, execution, debugging, and review histories
    # ------------------------------------------------------------------

    def _run_with_conn(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Execute a database operation under the store lock and manage connection."""
        conn = self._connect()
        try:
            with self._lock:
                return fn(conn)
        finally:
            if not self._is_memory:
                conn.close()

    def save_generation_result(
        self,
        result: Any,
        *,
        repository_id: str,
        owner_actor_id: str | None = None,
        expected_version: int | None = None,
    ) -> int:
        """Persist or update a GenerationResult record atomically."""
        return self._run_with_conn(
            lambda conn: save_generation_sync(
                conn,
                result,
                repository_id=repository_id,
                owner_actor_id=owner_actor_id,
                expected_version=expected_version,
            )
        )

    def get_generation_result(self, generation_id: str) -> Any | None:
        """Load durable GenerationResult by ID or return None if absent."""
        item = self._run_with_conn(
            lambda conn: get_generation_sync(conn, generation_id)
        )
        return item[0] if item is not None else None

    def list_generation_results(
        self,
        *,
        repository_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Any]:
        """List persisted GenerationResult records ordered newest first."""
        items = self._run_with_conn(
            lambda conn: list_generations_sync(
                conn, repository_id=repository_id, limit=limit, offset=offset
            )
        )
        return [item[0] for item in items]

    def delete_generation_result(self, generation_id: str) -> bool:
        """Delete a persisted GenerationResult record by ID."""
        return self._run_with_conn(
            lambda conn: delete_generation_sync(conn, generation_id)
        )

    def save_verification_report(
        self,
        report: Any,
        *,
        repository_id: str,
        generation_id: str | None = None,
        owner_actor_id: str | None = None,
        expected_version: int | None = None,
    ) -> int:
        """Persist or update a VerificationReport record atomically."""
        return self._run_with_conn(
            lambda conn: save_execution_sync(
                conn,
                report,
                repository_id=repository_id,
                generation_id=generation_id,
                owner_actor_id=owner_actor_id,
                expected_version=expected_version,
            )
        )

    def get_verification_report(self, execution_id: str) -> Any | None:
        """Load durable VerificationReport by execution ID or return None."""
        item = self._run_with_conn(lambda conn: get_execution_sync(conn, execution_id))
        return item[0] if item is not None else None

    def list_verification_reports(
        self,
        *,
        repository_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Any]:
        """List persisted VerificationReport records ordered newest first."""
        items = self._run_with_conn(
            lambda conn: list_executions_sync(
                conn, repository_id=repository_id, limit=limit, offset=offset
            )
        )
        return [item[0] for item in items]

    def delete_verification_report(self, execution_id: str) -> bool:
        """Delete a persisted VerificationReport record by execution ID."""
        return self._run_with_conn(
            lambda conn: delete_execution_sync(conn, execution_id)
        )

    def save_repair_result(
        self,
        result: Any,
        *,
        repository_id: str,
        owner_actor_id: str | None = None,
        expected_version: int | None = None,
    ) -> int:
        """Persist or update a RepairResult and its attempt rows atomically."""
        return self._run_with_conn(
            lambda conn: save_repair_sync(
                conn,
                result,
                repository_id=repository_id,
                owner_actor_id=owner_actor_id,
                expected_version=expected_version,
            )
        )

    def get_repair_result(self, repair_id: str) -> Any | None:
        """Load durable RepairResult by repair ID or return None."""
        item = self._run_with_conn(lambda conn: get_repair_sync(conn, repair_id))
        return item[0] if item is not None else None

    def get_repair_attempts(self, repair_id: str) -> list[Any] | None:
        """Load durable RepairAttempt list for a repair ID or return None."""
        return self._run_with_conn(
            lambda conn: get_repair_attempts_sync(conn, repair_id)
        )

    def list_repair_results(
        self,
        *,
        repository_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Any]:
        """List persisted RepairResult records ordered newest first."""
        items = self._run_with_conn(
            lambda conn: list_repairs_sync(
                conn, repository_id=repository_id, limit=limit, offset=offset
            )
        )
        return [item[0] for item in items]

    def delete_repair_result(self, repair_id: str) -> bool:
        """Delete a persisted RepairResult record (cascading attempts)."""
        return self._run_with_conn(lambda conn: delete_repair_sync(conn, repair_id))

    def save_review_report(
        self,
        report: Any,
        *,
        repository_id: str,
        secondary_repo_id: str | None = None,
        owner_actor_id: str | None = None,
        expected_version: int | None = None,
    ) -> int:
        """Persist or update a ReviewReport record atomically."""
        return self._run_with_conn(
            lambda conn: save_review_sync(
                conn,
                report,
                repository_id=repository_id,
                secondary_repo_id=secondary_repo_id,
                owner_actor_id=owner_actor_id,
                expected_version=expected_version,
            )
        )

    def get_review_report(self, review_id: str) -> Any | None:
        """Load durable ReviewReport by ID or return None."""
        item = self._run_with_conn(lambda conn: get_review_sync(conn, review_id))
        return item[0] if item is not None else None

    def list_review_reports(
        self,
        *,
        repository_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Any]:
        """List persisted ReviewReport records ordered newest first."""
        items = self._run_with_conn(
            lambda conn: list_reviews_sync(
                conn, repository_id=repository_id, limit=limit, offset=offset
            )
        )
        return [item[0] for item in items]

    def delete_review_report(self, review_id: str) -> bool:
        """Delete a persisted ReviewReport record by ID."""
        return self._run_with_conn(lambda conn: delete_review_sync(conn, review_id))

    def prune_service_histories(self, *, older_than_iso: str) -> dict[str, int]:
        """Prune service history records older than older_than_iso atomically."""
        return self._run_with_conn(
            lambda conn: prune_histories_sync(conn, older_than_iso=older_than_iso)
        )
