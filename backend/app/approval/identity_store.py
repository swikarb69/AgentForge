"""SQLite persistence for external OIDC identity mapping, permissions, and sessions.

Maps verified external ``(issuer, subject)`` pairs onto stable internal
AgentForge ``actor_id`` identifiers while preserving legacy user records,
enforcing explicit authorized account linking, preventing email-based account
takeover, recording tamper-evident identity audit events, and backing BFF
server-side OIDC sessions and PKCE authorization states.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from backend.app.approval.artifact_vault import (
    SqliteArtifactVault,
    resolve_vault_db_path,
)
from backend.app.approval.exceptions import (
    ApprovalValidationError,
    IdentityVerificationError,
    UnauthorizedApproverError,
)
from backend.app.approval.identity import UserIdentity
from backend.app.approval.models import ApprovalRole
from backend.app.review.models import redact_secrets

IDENTITY_SCHEMA_LATEST_VERSION = 3

_FORBIDDEN_AUDIT_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "id_token",
        "authorization_code",
        "code",
        "code_verifier",
        "client_secret",
        "password",
        "private_key",
        "authorization",
    }
)


def _sanitize_identity_metadata(value: Any) -> Any:
    """Recursively strip or redact secret-like keys and values before auditing."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).strip().lower() in _FORBIDDEN_AUDIT_KEYS:
                sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = _sanitize_identity_metadata(v)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_identity_metadata(item) for item in value]
    return value


def _hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest for opaque session/state secrets."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class StoredUserRecord(BaseModel):
    """Internal AgentForge user profile stored in SQLite."""

    actor_id: str
    username: str
    display_name: str
    email: str | None = None
    email_verified: bool = False
    is_disabled: bool = False
    disabled_at: str | None = None
    disabled_by: str | None = None
    disabled_reason: str | None = None
    roles: list[ApprovalRole] = Field(default_factory=list)
    repository_permissions: dict[str, list[str]] = Field(default_factory=dict)
    is_legacy: bool = False
    created_at: str
    updated_at: str


class ExternalIdentityLink(BaseModel):
    """Active or historical external OIDC ``(issuer, subject)`` link record."""

    link_id: str
    actor_id: str
    issuer: str
    subject: str
    provider_name: str = "keycloak"
    email_at_link: str | None = None
    email_verified: bool = False
    linked_by: str
    linked_at: str
    is_active: bool = True
    unlinked_by: str | None = None
    unlinked_at: str | None = None


class IdentityAuditRecord(BaseModel):
    """Immutable identity and authentication audit event."""

    event_id: str
    event_type: str
    actor_id: str
    issuer: str | None = None
    subject: str | None = None
    outcome: str
    reason: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class OidcAuthStateRecord(BaseModel):
    """Server-side PKCE + Login-CSRF state bound to an HttpOnly state cookie."""

    state: str
    nonce: str
    code_verifier: str
    redirect_path: str
    client_binding_hash: str
    expires_at: str
    used: bool = False


class BffSessionRecord(BaseModel):
    """Server-side authenticated BFF user session (no raw tokens stored)."""

    session_id_hash: str
    actor_id: str
    issuer: str
    subject: str
    username: str
    display_name: str
    email: str | None = None
    roles: list[ApprovalRole] = Field(default_factory=list)
    csrf_token: str
    expires_at: str
    created_at: str


class SqliteIdentityStore:
    """Durable SQLite store for external identity mapping, ACLs, and BFF sessions."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        vault: SqliteArtifactVault | None = None,
        target_version: int = IDENTITY_SCHEMA_LATEST_VERSION,
    ) -> None:
        if target_version < 1 or target_version > IDENTITY_SCHEMA_LATEST_VERSION:
            raise ApprovalValidationError(
                f"Unsupported identity schema target_version={target_version}."
            )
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
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)

        conn = self._connect()
        try:
            self._migrate_up(conn, target_version=target_version)
        finally:
            if not self._is_memory:
                conn.close()

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                raise ApprovalValidationError(
                    "In-memory SQLite identity store not initialized."
                )
            return self._mem_conn
        conn = sqlite3.connect(self._db_target, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def get_schema_version(self) -> int:
        """Return the highest applied identity schema migration version."""
        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    """
                    SELECT COALESCE(MAX(version), 0) AS ver
                    FROM identity_schema_migrations
                    """
                ).fetchone()
                return int(row["ver"]) if row is not None else 0
        except sqlite3.OperationalError:
            return 0
        finally:
            if not self._is_memory:
                conn.close()

    def migrate_to(self, target_version: int) -> int:
        """Migrate schema forward or roll back cleanly to ``target_version``."""
        if target_version < 0 or target_version > IDENTITY_SCHEMA_LATEST_VERSION:
            raise ApprovalValidationError(
                f"Invalid identity migration target_version={target_version}."
            )
        conn = self._connect()
        try:
            current = self._current_version_unlocked(conn)
            if target_version > current:
                self._migrate_up(conn, target_version=target_version)
            elif target_version < current:
                self._migrate_down(conn, target_version=target_version)
            return self._current_version_unlocked(conn)
        finally:
            if not self._is_memory:
                conn.close()

    def _current_version_unlocked(self, conn: sqlite3.Connection) -> int:
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS ver "
                "FROM identity_schema_migrations"
            ).fetchone()
            return int(row["ver"]) if row is not None else 0
        except sqlite3.OperationalError:
            return 0

    def _migrate_up(self, conn: sqlite3.Connection, *, target_version: int) -> None:
        with self._lock:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS identity_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            current = self._current_version_unlocked(conn)

            if target_version >= 1 and current < 1:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        actor_id TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        email TEXT,
                        email_verified INTEGER NOT NULL DEFAULT 0
                            CHECK (email_verified IN (0, 1)),
                        is_disabled INTEGER NOT NULL DEFAULT 0
                            CHECK (is_disabled IN (0, 1)),
                        roles_json TEXT NOT NULL DEFAULT '[]',
                        is_legacy INTEGER NOT NULL DEFAULT 0
                            CHECK (is_legacy IN (0, 1)),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS external_identities (
                        link_id TEXT PRIMARY KEY,
                        actor_id TEXT NOT NULL REFERENCES users(actor_id),
                        issuer TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        provider_name TEXT NOT NULL DEFAULT 'keycloak',
                        email_at_link TEXT,
                        email_verified INTEGER NOT NULL DEFAULT 0
                            CHECK (email_verified IN (0, 1)),
                        linked_by TEXT NOT NULL,
                        linked_at TEXT NOT NULL,
                        is_active INTEGER NOT NULL DEFAULT 1
                            CHECK (is_active IN (0, 1)),
                        unlinked_by TEXT,
                        unlinked_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_active_external_identity
                    ON external_identities (issuer, subject)
                    WHERE is_active = 1
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_external_identities_actor
                    ON external_identities (actor_id, is_active)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_repository_permissions (
                        actor_id TEXT NOT NULL REFERENCES users(actor_id),
                        repository_id TEXT NOT NULL,
                        permission TEXT NOT NULL,
                        granted_by TEXT NOT NULL,
                        granted_at TEXT NOT NULL,
                        PRIMARY KEY (actor_id, repository_id, permission)
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO identity_schema_migrations (
                        version, name, applied_at
                    )
                    VALUES (1, 'identity_mapping_core_v1', ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )

            current = self._current_version_unlocked(conn)
            if target_version >= 2 and current < 2:
                user_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(users)").fetchall()
                }
                if "disabled_at" not in user_cols:
                    conn.execute("ALTER TABLE users ADD COLUMN disabled_at TEXT")
                if "disabled_by" not in user_cols:
                    conn.execute("ALTER TABLE users ADD COLUMN disabled_by TEXT")
                if "disabled_reason" not in user_cols:
                    conn.execute("ALTER TABLE users ADD COLUMN disabled_reason TEXT")

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS identity_audit_events (
                        row_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT UNIQUE NOT NULL,
                        event_type TEXT NOT NULL,
                        actor_id TEXT NOT NULL,
                        issuer TEXT,
                        subject TEXT,
                        outcome TEXT NOT NULL,
                        reason TEXT,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_identity_audit_actor
                    ON identity_audit_events (actor_id, row_seq)
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_identity_audit_immutable_update
                    BEFORE UPDATE ON identity_audit_events
                    BEGIN
                        SELECT RAISE(ABORT, 'identity_audit_events are append-only');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_identity_audit_immutable_delete
                    BEFORE DELETE ON identity_audit_events
                    BEGIN
                        SELECT RAISE(ABORT, 'identity_audit_events are append-only');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS oidc_auth_states (
                        state TEXT PRIMARY KEY,
                        nonce TEXT NOT NULL,
                        code_verifier TEXT NOT NULL,
                        redirect_path TEXT NOT NULL,
                        client_binding_hash TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        used INTEGER NOT NULL DEFAULT 0 CHECK (used IN (0, 1))
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bff_sessions (
                        session_id_hash TEXT PRIMARY KEY,
                        actor_id TEXT NOT NULL REFERENCES users(actor_id),
                        issuer TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        username TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        email TEXT,
                        roles_json TEXT NOT NULL DEFAULT '[]',
                        csrf_token TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO identity_schema_migrations (
                        version, name, applied_at
                    )
                    VALUES (2, 'identity_sessions_and_audit_v2', ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )

            if target_version >= 3 and current < 3:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_bff_sessions_identity
                    ON bff_sessions (actor_id, issuer, subject)
                    """
                )
                conn.execute(
                    """
                    DELETE FROM bff_sessions
                    WHERE NOT EXISTS (
                        SELECT 1 FROM external_identities e
                        WHERE e.actor_id = bff_sessions.actor_id
                          AND e.issuer = bff_sessions.issuer
                          AND e.subject = bff_sessions.subject
                          AND e.is_active = 1
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO identity_schema_migrations (
                        version, name, applied_at
                    )
                    VALUES (3, 'bff_session_identity_binding_v3', ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
            conn.commit()

    def _migrate_down(self, conn: sqlite3.Connection, *, target_version: int) -> None:
        with self._lock:
            current = self._current_version_unlocked(conn)
            if current >= 3 and target_version < 3:
                conn.execute("DROP INDEX IF EXISTS idx_bff_sessions_identity")
                conn.execute("DELETE FROM identity_schema_migrations WHERE version = 3")
            if current >= 2 and target_version < 2:
                conn.execute("DROP TABLE IF EXISTS bff_sessions")
                conn.execute("DROP TABLE IF EXISTS oidc_auth_states")
                conn.execute(
                    "DROP TRIGGER IF EXISTS trg_identity_audit_immutable_update"
                )
                conn.execute(
                    "DROP TRIGGER IF EXISTS trg_identity_audit_immutable_delete"
                )
                conn.execute("DROP TABLE IF EXISTS identity_audit_events")
                conn.execute("DELETE FROM identity_schema_migrations WHERE version = 2")
            if current >= 1 and target_version < 1:
                conn.execute("DROP TABLE IF EXISTS user_repository_permissions")
                conn.execute("DROP TABLE IF EXISTS external_identities")
                conn.execute("DROP TABLE IF EXISTS users")
                conn.execute("DELETE FROM identity_schema_migrations WHERE version = 1")
            conn.commit()

    # ------------------------------------------------------------------
    # Audit logging
    # ------------------------------------------------------------------

    def record_audit_event(
        self,
        *,
        event_type: str,
        actor_id: str,
        outcome: str,
        reason: str | None = None,
        issuer: str | None = None,
        subject: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> IdentityAuditRecord:
        """Append an immutable identity/security audit event."""
        event_id = f"idevt_{uuid4().hex[:16]}"
        created_at = datetime.now(UTC).isoformat()
        clean_reason = redact_secrets(reason) if reason else None
        clean_meta = _sanitize_identity_metadata(metadata or {})
        meta_json = json.dumps(
            clean_meta, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )

        conn = self._connect()
        try:
            with self._lock:
                conn.execute(
                    """
                    INSERT INTO identity_audit_events (
                        event_id, event_type, actor_id, issuer, subject,
                        outcome, reason, metadata_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        event_type,
                        actor_id.strip() or "anonymous",
                        issuer,
                        subject,
                        outcome,
                        clean_reason,
                        meta_json,
                        created_at,
                    ),
                )
                conn.commit()
        finally:
            if not self._is_memory:
                conn.close()

        return IdentityAuditRecord(
            event_id=event_id,
            event_type=event_type,
            actor_id=actor_id.strip() or "anonymous",
            issuer=issuer,
            subject=subject,
            outcome=outcome,
            reason=clean_reason,
            metadata=clean_meta,
            created_at=created_at,
        )

    def list_audit_events(
        self,
        *,
        actor_id: str | None = None,
        event_type: str | None = None,
    ) -> list[IdentityAuditRecord]:
        """List identity audit events chronologically."""
        conn = self._connect()
        try:
            with self._lock:
                if actor_id is not None and event_type is not None:
                    rows = conn.execute(
                        """
                        SELECT event_id, event_type, actor_id, issuer, subject,
                               outcome, reason, metadata_json, created_at
                        FROM identity_audit_events
                        WHERE actor_id = ? AND event_type = ?
                        ORDER BY row_seq ASC
                        """,
                        (actor_id, event_type),
                    ).fetchall()
                elif actor_id is not None:
                    rows = conn.execute(
                        """
                        SELECT event_id, event_type, actor_id, issuer, subject,
                               outcome, reason, metadata_json, created_at
                        FROM identity_audit_events
                        WHERE actor_id = ?
                        ORDER BY row_seq ASC
                        """,
                        (actor_id,),
                    ).fetchall()
                elif event_type is not None:
                    rows = conn.execute(
                        """
                        SELECT event_id, event_type, actor_id, issuer, subject,
                               outcome, reason, metadata_json, created_at
                        FROM identity_audit_events
                        WHERE event_type = ?
                        ORDER BY row_seq ASC
                        """,
                        (event_type,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT event_id, event_type, actor_id, issuer, subject,
                               outcome, reason, metadata_json, created_at
                        FROM identity_audit_events
                        ORDER BY row_seq ASC
                        """
                    ).fetchall()
        finally:
            if not self._is_memory:
                conn.close()

        return [self._row_to_audit_unlocked(r) for r in rows]

    @staticmethod
    def _row_to_audit_unlocked(r: sqlite3.Row) -> IdentityAuditRecord:
        return IdentityAuditRecord(
            event_id=str(r["event_id"]),
            event_type=str(r["event_type"]),
            actor_id=str(r["actor_id"]),
            issuer=r["issuer"],
            subject=r["subject"],
            outcome=str(r["outcome"]),
            reason=r["reason"],
            metadata=json.loads(str(r["metadata_json"])),
            created_at=str(r["created_at"]),
        )

    def list_users(
        self,
        authorizing_actor: UserIdentity,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[StoredUserRecord]:
        """List internal AgentForge user records (ADMIN only)."""
        if not authorizing_actor.is_authenticated:
            raise IdentityVerificationError("Authorizing actor is not authenticated.")
        if ApprovalRole.ADMIN not in authorizing_actor.roles:
            raise UnauthorizedApproverError(
                "Only an authenticated ADMIN may list directory users."
            )

        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        conn = self._connect()
        try:
            with self._lock:
                rows = conn.execute(
                    """
                    SELECT * FROM users
                    ORDER BY created_at ASC, actor_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (safe_limit, safe_offset),
                ).fetchall()
                return [self._row_to_user_unlocked(conn, row) for row in rows]
        finally:
            if not self._is_memory:
                conn.close()

    # ------------------------------------------------------------------
    # User & Permission Persistence
    # ------------------------------------------------------------------

    def _load_repo_perms_unlocked(
        self, conn: sqlite3.Connection, actor_id: str
    ) -> dict[str, list[str]]:
        rows = conn.execute(
            """
            SELECT repository_id, permission
            FROM user_repository_permissions
            WHERE actor_id = ?
            ORDER BY repository_id ASC, permission ASC
            """,
            (actor_id,),
        ).fetchall()
        perms: dict[str, list[str]] = {}
        for row in rows:
            perms.setdefault(str(row["repository_id"]), []).append(
                str(row["permission"])
            )
        return perms

    def _row_to_user_unlocked(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> StoredUserRecord:
        actor_id = str(row["actor_id"])
        raw_roles = json.loads(str(row["roles_json"]))
        parsed_roles: list[ApprovalRole] = []
        for item in raw_roles:
            try:
                parsed_roles.append(ApprovalRole(str(item)))
            except ValueError:
                continue
        col_names = set(row.keys())
        return StoredUserRecord(
            actor_id=actor_id,
            username=str(row["username"]),
            display_name=str(row["display_name"]),
            email=row["email"],
            email_verified=bool(row["email_verified"]),
            is_disabled=bool(row["is_disabled"]),
            disabled_at=row["disabled_at"] if "disabled_at" in col_names else None,
            disabled_by=row["disabled_by"] if "disabled_by" in col_names else None,
            disabled_reason=(
                row["disabled_reason"] if "disabled_reason" in col_names else None
            ),
            roles=parsed_roles,
            repository_permissions=self._load_repo_perms_unlocked(conn, actor_id),
            is_legacy=bool(row["is_legacy"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def ensure_user(
        self,
        *,
        actor_id: str,
        username: str,
        display_name: str,
        email: str | None = None,
        email_verified: bool = False,
        roles: list[ApprovalRole] | None = None,
        repository_permissions: dict[str, list[str]] | None = None,
        is_legacy: bool = False,
        actor_authorizing: UserIdentity | None = None,
    ) -> StoredUserRecord:
        """Create or preserve an internal AgentForge user record.

        If ``actor_id`` already exists, it preserves the existing record without
        altering ``actor_id`` or silently merging across emails.
        """
        clean_id = actor_id.strip()
        clean_username = username.strip()
        if not clean_id or not clean_username:
            raise ApprovalValidationError("actor_id and username must not be empty.")
        now = datetime.now(UTC).isoformat()
        grantor = actor_authorizing.actor_id if actor_authorizing else "system"

        conn = self._connect()
        try:
            with self._lock:
                existing = conn.execute(
                    "SELECT * FROM users WHERE actor_id = ?",
                    (clean_id,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_user_unlocked(conn, existing)

                role_values = [r.value for r in (roles or [])]
                conn.execute(
                    """
                    INSERT INTO users (
                        actor_id, username, display_name, email, email_verified,
                        is_disabled, roles_json, is_legacy, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        clean_id,
                        clean_username,
                        display_name.strip() or clean_username,
                        email,
                        1 if email_verified else 0,
                        json.dumps(role_values),
                        1 if is_legacy else 0,
                        now,
                        now,
                    ),
                )
                for repo_id, perms in (repository_permissions or {}).items():
                    clean_repo = repo_id.strip()
                    if not clean_repo:
                        continue
                    for perm in perms:
                        clean_perm = perm.strip().lower()
                        if not clean_perm:
                            continue
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO user_repository_permissions (
                                actor_id, repository_id, permission,
                                granted_by, granted_at
                            )
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (clean_id, clean_repo, clean_perm, grantor, now),
                        )
                conn.commit()
                created = conn.execute(
                    "SELECT * FROM users WHERE actor_id = ?",
                    (clean_id,),
                ).fetchone()
                if created is None:
                    raise ApprovalValidationError("Failed to persist user record.")
                return self._row_to_user_unlocked(conn, created)
        finally:
            if not self._is_memory:
                conn.close()

    def get_user(self, actor_id: str) -> StoredUserRecord | None:
        """Fetch stored internal user record by ``actor_id``."""
        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    "SELECT * FROM users WHERE actor_id = ?",
                    (actor_id.strip(),),
                ).fetchone()
                if row is None:
                    return None
                return self._row_to_user_unlocked(conn, row)
        finally:
            if not self._is_memory:
                conn.close()

    def grant_repository_permission(
        self,
        *,
        authorizing_actor: UserIdentity,
        target_actor_id: str,
        repository_id: str,
        permission: str,
    ) -> StoredUserRecord:
        """Explicitly grant a repository permission to an existing internal user."""
        if (
            not authorizing_actor.is_authenticated
            or ApprovalRole.ADMIN not in authorizing_actor.roles
        ):
            raise UnauthorizedApproverError(
                "Only an authenticated ADMIN may grant repository permissions."
            )
        clean_target = target_actor_id.strip()
        clean_repo = repository_id.strip()
        clean_perm = permission.strip().lower()
        if not clean_target or not clean_repo or not clean_perm:
            raise ApprovalValidationError(
                "target_actor_id, repository_id, and permission are required."
            )
        now = datetime.now(UTC).isoformat()

        conn = self._connect()
        try:
            with self._lock:
                user_row = conn.execute(
                    "SELECT * FROM users WHERE actor_id = ?",
                    (clean_target,),
                ).fetchone()
                if user_row is None:
                    raise ApprovalValidationError(
                        f"Target user '{clean_target}' does not exist."
                    )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO user_repository_permissions (
                        actor_id, repository_id, permission, granted_by, granted_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        clean_target,
                        clean_repo,
                        clean_perm,
                        authorizing_actor.actor_id,
                        now,
                    ),
                )
                conn.commit()
                return self._row_to_user_unlocked(conn, user_row)
        finally:
            if not self._is_memory:
                conn.close()

    def get_external_link(
        self, *, issuer: str, subject: str
    ) -> ExternalIdentityLink | None:
        """Retrieve the active external identity mapping for ``(issuer, subject)``."""
        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    """
                    SELECT * FROM external_identities
                    WHERE issuer = ? AND subject = ? AND is_active = 1
                    """,
                    (issuer.strip(), subject.strip()),
                ).fetchone()
                if row is None:
                    return None
                return ExternalIdentityLink(
                    link_id=str(row["link_id"]),
                    actor_id=str(row["actor_id"]),
                    issuer=str(row["issuer"]),
                    subject=str(row["subject"]),
                    provider_name=str(row["provider_name"]),
                    email_at_link=row["email_at_link"],
                    email_verified=bool(row["email_verified"]),
                    linked_by=str(row["linked_by"]),
                    linked_at=str(row["linked_at"]),
                    is_active=bool(row["is_active"]),
                    unlinked_by=row["unlinked_by"],
                    unlinked_at=row["unlinked_at"],
                )
        finally:
            if not self._is_memory:
                conn.close()

    def resolve_or_provision_oidc_identity(
        self,
        *,
        issuer: str,
        subject: str,
        username: str,
        display_name: str,
        email: str | None = None,
        email_verified: bool = False,
        auto_provision: bool = True,
    ) -> StoredUserRecord:
        """Resolve an internal user strictly by ``(issuer, subject)``.

        Security guarantees:
        - NEVER matches or merges onto existing accounts using ``email``.
        - Fails closed if the resolved account is disabled.
        - Newly auto-provisioned accounts start with ZERO roles and ZERO
          repository permissions (least privilege).
        """
        clean_iss = issuer.strip()
        clean_sub = subject.strip()
        if not clean_iss or not clean_sub:
            raise IdentityVerificationError("Missing OIDC issuer or subject claim.")

        now = datetime.now(UTC).isoformat()
        clean_username = (username or clean_sub).strip() or clean_sub
        clean_display = (display_name or clean_username).strip() or clean_username

        for attempt in range(10):
            conn = self._connect()
            try:
                with self._lock:
                    if conn.in_transaction:
                        conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        link = conn.execute(
                            """
                            SELECT actor_id FROM external_identities
                            WHERE issuer = ? AND subject = ? AND is_active = 1
                            """,
                            (clean_iss, clean_sub),
                        ).fetchone()

                        if link is not None:
                            actor_id = str(link["actor_id"])
                            user_row = conn.execute(
                                "SELECT * FROM users WHERE actor_id = ?",
                                (actor_id,),
                            ).fetchone()
                            if user_row is None:
                                conn.rollback()
                                raise IdentityVerificationError(
                                    "Mapped internal user record is missing."
                                )
                            if int(user_row["is_disabled"]) == 1:
                                conn.rollback()
                                raise IdentityVerificationError(
                                    f"User account '{actor_id}' is disabled."
                                )
                            # Update mutable profile fields without altering actor_id
                            conn.execute(
                                """
                                UPDATE users
                                SET username = ?, display_name = ?, email = ?,
                                    email_verified = ?, updated_at = ?
                                WHERE actor_id = ?
                                """,
                                (
                                    clean_username,
                                    clean_display,
                                    email,
                                    1 if email_verified else 0,
                                    now,
                                    actor_id,
                                ),
                            )
                            conn.commit()
                            refreshed = conn.execute(
                                "SELECT * FROM users WHERE actor_id = ?",
                                (actor_id,),
                            ).fetchone()
                            if refreshed is None:
                                raise IdentityVerificationError(
                                    "Mapped internal user record is missing."
                                )
                            return self._row_to_user_unlocked(conn, refreshed)

                        if not auto_provision:
                            conn.rollback()
                            raise IdentityVerificationError(
                                "External identity is not linked or provisioned "
                                "in AgentForge."
                            )

                        # Deterministic non-colliding actor_id keyed by (issuer, sub)
                        pair_digest = hashlib.sha256(
                            f"{clean_iss}\n{clean_sub}".encode()
                        ).hexdigest()[:24]
                        new_actor_id = f"usr_{pair_digest}"

                        existing_user = conn.execute(
                            "SELECT * FROM users WHERE actor_id = ?",
                            (new_actor_id,),
                        ).fetchone()
                        if existing_user is None:
                            conn.execute(
                                """
                                INSERT INTO users (
                                    actor_id, username, display_name, email,
                                    email_verified, is_disabled, roles_json, is_legacy,
                                    created_at, updated_at
                                )
                                VALUES (?, ?, ?, ?, ?, 0, '[]', 0, ?, ?)
                                """,
                                (
                                    new_actor_id,
                                    clean_username,
                                    clean_display,
                                    email,
                                    1 if email_verified else 0,
                                    now,
                                    now,
                                ),
                            )
                        elif int(existing_user["is_disabled"]) == 1:
                            conn.rollback()
                            raise IdentityVerificationError(
                                f"User account '{new_actor_id}' is disabled."
                            )

                        conn.execute(
                            """
                            INSERT INTO external_identities (
                                link_id, actor_id, issuer, subject, provider_name,
                                email_at_link, email_verified, linked_by, linked_at,
                                is_active
                            )
                            VALUES (
                                ?, ?, ?, ?, 'keycloak', ?, ?,
                                'system:auto_provision', ?, 1
                            )
                            """,
                            (
                                f"link_{uuid4().hex[:16]}",
                                new_actor_id,
                                clean_iss,
                                clean_sub,
                                email,
                                1 if email_verified else 0,
                                now,
                            ),
                        )
                        conn.commit()
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise

                    created = conn.execute(
                        "SELECT * FROM users WHERE actor_id = ?",
                        (new_actor_id,),
                    ).fetchone()
                    if created is None:
                        raise IdentityVerificationError(
                            "Provisioned user record is missing."
                        )
                    return self._row_to_user_unlocked(conn, created)
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    if attempt < 9:
                        time.sleep(0.01 * (attempt + 1))
                        continue
                raise
            finally:
                if not self._is_memory:
                    conn.close()

        raise IdentityVerificationError(
            "Unable to resolve or provision OIDC identity due to lock contention."
        )

    def link_external_identity(
        self,
        authorizing_actor: UserIdentity,
        *,
        target_actor_id: str,
        issuer: str,
        subject: str,
        provider_name: str = "keycloak",
        email: str | None = None,
        email_verified: bool = False,
    ) -> ExternalIdentityLink:
        """Explicitly link a verified ``(issuer, subject)`` to an internal user.

        Prevents duplicate identity linking, unverified linking, disabled-account
        linking, and unauthenticated or unauthorized account takeover.
        """
        if not authorizing_actor.is_authenticated:
            raise IdentityVerificationError("Authorizing actor is not authenticated.")
        if ApprovalRole.ADMIN not in authorizing_actor.roles:
            self.record_audit_event(
                event_type="permission_denied",
                actor_id=authorizing_actor.actor_id,
                issuer=issuer,
                subject=subject,
                outcome="denied",
                reason="Unauthorized attempt to link external identity.",
                metadata={"target_actor_id": target_actor_id},
            )
            raise UnauthorizedApproverError(
                "Only an authenticated ADMIN may link external identities."
            )

        clean_target = target_actor_id.strip()
        clean_iss = issuer.strip()
        clean_sub = subject.strip()
        if not clean_target or not clean_iss or not clean_sub:
            raise ApprovalValidationError(
                "target_actor_id, issuer, and subject are required for linking."
            )
        if not email_verified:
            self.record_audit_event(
                event_type="identity_linking_rejected",
                actor_id=authorizing_actor.actor_id,
                issuer=clean_iss,
                subject=clean_sub,
                outcome="failure",
                reason="Verified identity (email_verified=true) is required to link.",
                metadata={"target_actor_id": clean_target},
            )
            raise IdentityVerificationError(
                "Cannot link an unverified external identity."
            )

        now = datetime.now(UTC).isoformat()
        link_id = f"link_{uuid4().hex[:16]}"
        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    target_row = conn.execute(
                        "SELECT * FROM users WHERE actor_id = ?",
                        (clean_target,),
                    ).fetchone()
                    if target_row is None:
                        raise ApprovalValidationError(
                            f"Target user '{clean_target}' was not found."
                        )
                    if int(target_row["is_disabled"]) == 1:
                        raise IdentityVerificationError(
                            "Cannot link identity to disabled account "
                            f"'{clean_target}'."
                        )

                    dup = conn.execute(
                        """
                        SELECT actor_id FROM external_identities
                        WHERE issuer = ? AND subject = ? AND is_active = 1
                        """,
                        (clean_iss, clean_sub),
                    ).fetchone()
                    if dup is not None:
                        raise ApprovalValidationError(
                            "External identity (issuer, subject) is already actively "
                            f"linked to actor '{dup['actor_id']}'."
                        )

                    conn.execute(
                        """
                        INSERT INTO external_identities (
                            link_id, actor_id, issuer, subject, provider_name,
                            email_at_link, email_verified, linked_by, linked_at,
                            is_active
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 1)
                        """,
                        (
                            link_id,
                            clean_target,
                            clean_iss,
                            clean_sub,
                            provider_name.strip() or "keycloak",
                            email,
                            authorizing_actor.actor_id,
                            now,
                        ),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

        self.record_audit_event(
            event_type="identity_linked",
            actor_id=clean_target,
            issuer=clean_iss,
            subject=clean_sub,
            outcome="success",
            reason="External identity linked to internal user.",
            metadata={"linked_by": authorizing_actor.actor_id, "link_id": link_id},
        )
        return ExternalIdentityLink(
            link_id=link_id,
            actor_id=clean_target,
            issuer=clean_iss,
            subject=clean_sub,
            provider_name=provider_name.strip() or "keycloak",
            email_at_link=email,
            email_verified=True,
            linked_by=authorizing_actor.actor_id,
            linked_at=now,
            is_active=True,
        )

    def unlink_external_identity(
        self,
        authorizing_actor: UserIdentity,
        *,
        issuer: str,
        subject: str,
        reason: str = "Administrative unlink",
    ) -> None:
        """Deactivate an existing external identity link and record an audit event."""
        if not authorizing_actor.is_authenticated:
            raise IdentityVerificationError("Authorizing actor is not authenticated.")
        if ApprovalRole.ADMIN not in authorizing_actor.roles:
            raise UnauthorizedApproverError(
                "Only an authenticated ADMIN may unlink external identities."
            )
        clean_iss = issuer.strip()
        clean_sub = subject.strip()
        now = datetime.now(UTC).isoformat()

        actor_id: str | None = None
        revoked_sessions = 0
        for attempt in range(10):
            conn = self._connect()
            try:
                with self._lock:
                    if conn.in_transaction:
                        conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute(
                            """
                            SELECT link_id, actor_id FROM external_identities
                            WHERE issuer = ? AND subject = ? AND is_active = 1
                            """,
                            (clean_iss, clean_sub),
                        ).fetchone()
                        if row is None:
                            raise ApprovalValidationError(
                                "No active external identity link found to unlink."
                            )
                        actor_id = str(row["actor_id"])
                        conn.execute(
                            """
                            UPDATE external_identities
                            SET is_active = 0, unlinked_by = ?, unlinked_at = ?
                            WHERE link_id = ?
                            """,
                            (authorizing_actor.actor_id, now, str(row["link_id"])),
                        )
                        revoked_cur = conn.execute(
                            """
                            DELETE FROM bff_sessions
                            WHERE actor_id = ? AND issuer = ? AND subject = ?
                            """,
                            (actor_id, clean_iss, clean_sub),
                        )
                        revoked_sessions = int(revoked_cur.rowcount or 0)
                        conn.commit()
                        break
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
            except sqlite3.OperationalError as exc:
                if (
                    "locked" in str(exc).lower() or "busy" in str(exc).lower()
                ) and attempt < 9:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                raise
            finally:
                if not self._is_memory:
                    conn.close()
        else:
            raise IdentityVerificationError(
                "Unable to unlink identity due to SQLite lock contention."
            )

        if actor_id is None:
            raise IdentityVerificationError("Unlink failed without resolved actor_id.")
        self.record_audit_event(
            event_type="identity_unlinked",
            actor_id=actor_id,
            issuer=clean_iss,
            subject=clean_sub,
            outcome="success",
            reason=reason,
            metadata={
                "unlinked_by": authorizing_actor.actor_id,
                "revoked_sessions": revoked_sessions,
            },
        )

    def disable_user(
        self,
        authorizing_actor: UserIdentity,
        *,
        target_actor_id: str,
        reason: str,
    ) -> StoredUserRecord:
        """Disable an internal user account, revoke active BFF sessions, and audit."""
        if not authorizing_actor.is_authenticated:
            raise IdentityVerificationError("Authorizing actor is not authenticated.")
        if ApprovalRole.ADMIN not in authorizing_actor.roles:
            raise UnauthorizedApproverError(
                "Only an authenticated ADMIN may disable accounts."
            )
        clean_target = target_actor_id.strip()
        clean_reason = reason.strip()
        if not clean_reason:
            raise ApprovalValidationError("A non-empty reason is required to disable.")
        now = datetime.now(UTC).isoformat()

        record: StoredUserRecord | None = None
        revoked_sessions = 0
        for attempt in range(10):
            conn = self._connect()
            try:
                with self._lock:
                    if conn.in_transaction:
                        conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute(
                            "SELECT * FROM users WHERE actor_id = ?",
                            (clean_target,),
                        ).fetchone()
                        if row is None:
                            raise ApprovalValidationError(
                                f"User '{clean_target}' does not exist."
                            )
                        conn.execute(
                            """
                            UPDATE users
                            SET is_disabled = 1, disabled_at = ?, disabled_by = ?,
                                disabled_reason = ?, updated_at = ?
                            WHERE actor_id = ?
                            """,
                            (
                                now,
                                authorizing_actor.actor_id,
                                clean_reason,
                                now,
                                clean_target,
                            ),
                        )
                        revoked_cur = conn.execute(
                            "DELETE FROM bff_sessions WHERE actor_id = ?",
                            (clean_target,),
                        )
                        revoked_sessions = int(revoked_cur.rowcount or 0)
                        updated = conn.execute(
                            "SELECT * FROM users WHERE actor_id = ?",
                            (clean_target,),
                        ).fetchone()
                        if updated is None:
                            raise ApprovalValidationError(
                                f"User '{clean_target}' disappeared during update."
                            )
                        record = self._row_to_user_unlocked(conn, updated)
                        conn.commit()
                        break
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
            except sqlite3.OperationalError as exc:
                if (
                    "locked" in str(exc).lower() or "busy" in str(exc).lower()
                ) and attempt < 9:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                raise
            finally:
                if not self._is_memory:
                    conn.close()
        else:
            raise IdentityVerificationError(
                "Unable to disable account due to SQLite lock contention."
            )

        if record is None:
            raise IdentityVerificationError(
                "Account disablement failed without user record."
            )
        self.record_audit_event(
            event_type="account_disabled",
            actor_id=clean_target,
            outcome="success",
            reason=clean_reason,
            metadata={
                "disabled_by": authorizing_actor.actor_id,
                "revoked_sessions": revoked_sessions,
            },
        )
        return record

    # ------------------------------------------------------------------
    # BFF PKCE State & Session Management
    # ------------------------------------------------------------------

    def create_auth_state(
        self,
        *,
        state: str,
        nonce: str,
        code_verifier: str,
        redirect_path: str,
        client_binding_secret: str,
        ttl_seconds: int = 300,
    ) -> OidcAuthStateRecord:
        """Persist short-lived single-use OIDC PKCE authorization state."""
        expires_at = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()
        binding_hash = _hash_token(client_binding_secret)

        conn = self._connect()
        try:
            with self._lock:
                conn.execute(
                    """
                    INSERT INTO oidc_auth_states (
                        state, nonce, code_verifier, redirect_path,
                        client_binding_hash, expires_at, used
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        state,
                        nonce,
                        code_verifier,
                        redirect_path,
                        binding_hash,
                        expires_at,
                    ),
                )
                conn.commit()
        finally:
            if not self._is_memory:
                conn.close()

        return OidcAuthStateRecord(
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_path=redirect_path,
            client_binding_hash=binding_hash,
            expires_at=expires_at,
            used=False,
        )

    def consume_auth_state(
        self,
        *,
        state: str,
        client_binding_secret: str,
    ) -> OidcAuthStateRecord:
        """Atomically consume OIDC state after validating expiration and cookie bind."""
        if not state.strip() or not client_binding_secret.strip():
            raise IdentityVerificationError("Missing OIDC state or binding cookie.")
        expected_hash = _hash_token(client_binding_secret)

        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT * FROM oidc_auth_states WHERE state = ?",
                        (state.strip(),),
                    ).fetchone()
                    if row is None or int(row["used"]) == 1:
                        raise IdentityVerificationError(
                            "Invalid or already-consumed OIDC state."
                        )
                    if str(row["client_binding_hash"]) != expected_hash:
                        raise IdentityVerificationError(
                            "OIDC state client binding mismatch (possible login CSRF)."
                        )
                    expires = datetime.fromisoformat(str(row["expires_at"]))
                    if expires <= datetime.now(UTC):
                        conn.execute(
                            "UPDATE oidc_auth_states SET used = 1 WHERE state = ?",
                            (state.strip(),),
                        )
                        conn.commit()
                        raise IdentityVerificationError("OIDC state has expired.")

                    conn.execute(
                        "UPDATE oidc_auth_states SET used = 1 WHERE state = ?",
                        (state.strip(),),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

                return OidcAuthStateRecord(
                    state=str(row["state"]),
                    nonce=str(row["nonce"]),
                    code_verifier=str(row["code_verifier"]),
                    redirect_path=str(row["redirect_path"]),
                    client_binding_hash=str(row["client_binding_hash"]),
                    expires_at=str(row["expires_at"]),
                    used=True,
                )
        finally:
            if not self._is_memory:
                conn.close()

    def create_bff_session(
        self,
        *,
        session_token: str,
        actor_id: str,
        issuer: str,
        subject: str,
        username: str,
        display_name: str,
        email: str | None,
        roles: list[ApprovalRole],
        csrf_token: str,
        ttl_seconds: int = 28_800,
    ) -> BffSessionRecord:
        """Persist server-side BFF session keyed by SHA-256 hash of cookie token."""
        token_hash = _hash_token(session_token)
        now = datetime.now(UTC)
        created_at = now.isoformat()
        expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
        roles_json = json.dumps([r.value for r in roles])

        conn = self._connect()
        try:
            with self._lock:
                conn.execute(
                    """
                    INSERT INTO bff_sessions (
                        session_id_hash, actor_id, issuer, subject, username,
                        display_name, email, roles_json, csrf_token, expires_at,
                        created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        token_hash,
                        actor_id,
                        issuer,
                        subject,
                        username,
                        display_name,
                        email,
                        roles_json,
                        csrf_token,
                        expires_at,
                        created_at,
                    ),
                )
                conn.commit()
        finally:
            if not self._is_memory:
                conn.close()

        return BffSessionRecord(
            session_id_hash=token_hash,
            actor_id=actor_id,
            issuer=issuer,
            subject=subject,
            username=username,
            display_name=display_name,
            email=email,
            roles=roles,
            csrf_token=csrf_token,
            expires_at=expires_at,
            created_at=created_at,
        )

    def get_bff_session(self, session_token: str) -> BffSessionRecord | None:
        """Look up active non-expired BFF session and verify user is not disabled."""
        if not session_token or not session_token.strip():
            return None
        token_hash = _hash_token(session_token.strip())

        conn = self._connect()
        try:
            with self._lock:
                row = conn.execute(
                    """
                    SELECT s.*, u.is_disabled,
                           CASE
                               WHEN s.issuer = '' OR s.subject = '' THEN 0
                               WHEN EXISTS (
                                   SELECT 1 FROM external_identities e
                                   WHERE e.actor_id = s.actor_id
                                     AND e.issuer = s.issuer
                                     AND e.subject = s.subject
                                     AND e.is_active = 1
                               ) THEN 1
                               ELSE 0
                           END AS has_active_link
                    FROM bff_sessions s
                    JOIN users u ON u.actor_id = s.actor_id
                    WHERE s.session_id_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()
                if row is None:
                    return None
                if int(row["is_disabled"]) == 1 or int(row["has_active_link"]) != 1:
                    conn.execute(
                        "DELETE FROM bff_sessions WHERE session_id_hash = ?",
                        (token_hash,),
                    )
                    conn.commit()
                    return None
                expires = datetime.fromisoformat(str(row["expires_at"]))
                if expires <= datetime.now(UTC):
                    conn.execute(
                        "DELETE FROM bff_sessions WHERE session_id_hash = ?",
                        (token_hash,),
                    )
                    conn.commit()
                    return None
                raw_roles = json.loads(str(row["roles_json"]))
                roles = [ApprovalRole(str(r)) for r in raw_roles]
                return BffSessionRecord(
                    session_id_hash=str(row["session_id_hash"]),
                    actor_id=str(row["actor_id"]),
                    issuer=str(row["issuer"]),
                    subject=str(row["subject"]),
                    username=str(row["username"]),
                    display_name=str(row["display_name"]),
                    email=row["email"],
                    roles=roles,
                    csrf_token=str(row["csrf_token"]),
                    expires_at=str(row["expires_at"]),
                    created_at=str(row["created_at"]),
                )
        finally:
            if not self._is_memory:
                conn.close()

    def delete_bff_session(self, session_token: str) -> BffSessionRecord | None:
        """Invalidate a server-side BFF session on logout."""
        if not session_token or not session_token.strip():
            return None
        existing = self.get_bff_session(session_token)
        token_hash = _hash_token(session_token.strip())
        conn = self._connect()
        try:
            with self._lock:
                conn.execute(
                    "DELETE FROM bff_sessions WHERE session_id_hash = ?",
                    (token_hash,),
                )
                conn.commit()
        finally:
            if not self._is_memory:
                conn.close()
        return existing
