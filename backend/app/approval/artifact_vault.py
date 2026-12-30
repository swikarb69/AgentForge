"""Durable content-addressed server-side artifact vault.

Stores exact patch bytes and trusted upstream evidence (plan, generation,
and repair metadata) in SQLite with schema migrations, SQL-level immutability
triggers, cryptographic SHA-256 verification on store and retrieval,
repository isolation, and actor access-control enforcement.
"""

from __future__ import annotations

import hmac
import json
import re
import sqlite3
import threading
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from backend.app.approval.exceptions import (
    ArtifactMismatchError,
    ArtifactVaultError,
    IdentityVerificationError,
    RepositoryPermissionError,
)
from backend.app.approval.identity import RepositoryPermission, UserIdentity
from backend.app.approval.integrity import (
    compute_bytes_sha256,
    compute_json_sha256,
    verify_patch_integrity,
)
from backend.app.approval.models import ApprovalRole
from backend.app.core.config import is_forbidden_db_path, settings

_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "gemini_api_key",
        "github_token",
        "api_key",
        "secret",
        "password",
        "authorization",
        "broker_auth_token",
    }
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"ghp_[0-9A-Za-z]{20,}"),
    re.compile(r"github_pat_[0-9A-Za-z_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z]{20,}"),
    re.compile(r"Bearer\s+[0-9A-Za-z._-]{16,}", re.IGNORECASE),
)


class ArtifactType(StrEnum):
    """Classification of stored patch artifacts."""

    GENERATED_PATCH = "generated_patch"
    REPAIRED_PATCH = "repaired_patch"
    PATCH = "patch"


class ArtifactProvenance(BaseModel):
    """Trusted server-side provenance for a stored artifact."""

    source_stage: str = Field(description="Pipeline stage creating the artifact")
    created_by: str = Field(description="Trusted actor or service identity")
    workflow_id: str | None = Field(default=None)
    parent_artifact_id: str | None = Field(default=None)
    provider_type: str | None = Field(default=None)


class ArtifactEvidence(BaseModel):
    """Trusted server-side evidence bound alongside the patch artifact."""

    plan: dict[str, Any] | None = Field(default=None)
    generation_result: dict[str, Any] | None = Field(default=None)
    repair_result: dict[str, Any] | None = Field(default=None)
    authorized_files: list[str] = Field(default_factory=list)
    plan_id: str | None = Field(default=None)
    plan_hash: str | None = Field(default=None)
    generation_id: str | None = Field(default=None)
    repair_id: str | None = Field(default=None)


class StoredArtifact(BaseModel):
    """Immutable server-side patch artifact and verified evidence record."""

    artifact_id: str
    repository_id: str
    candidate_id: str
    artifact_version: int
    artifact_type: ArtifactType
    patch_bytes: bytes
    patch_sha256: str
    plan_id: str | None = None
    plan_hash: str | None = None
    generation_id: str | None = None
    repair_id: str | None = None
    evidence: ArtifactEvidence
    evidence_digest: str
    provenance: ArtifactProvenance
    owner_id: str
    allowed_readers: list[str] = Field(default_factory=list)
    created_at: str

    @property
    def patch_content(self) -> str:
        """Decode exact verified UTF-8 patch bytes without normalization."""
        return self.patch_bytes.decode("utf-8")


def resolve_vault_db_path(db_path: str | Path | None = None) -> str:
    """Resolve SQLite path for artifact vault and governance storage.

    Production always requires a persistent disk-backed SQLite database from
    ``DATABASE_URL`` (or explicit disk path) and rejects ``:memory:``.
    """
    if db_path is not None:
        raw = str(db_path)
        if raw == ":memory:" and settings.is_production:
            raise ArtifactVaultError(
                "In-memory artifact vault is prohibited in production."
            )
        if is_forbidden_db_path(raw):
            raise ArtifactVaultError(
                f"Refusing to open protected application database: {raw}"
            )
        return raw

    if settings.STORAGE_BACKEND == "sqlite" or settings.is_production:
        db_url = settings.DATABASE_URL
        if is_forbidden_db_path(db_url):
            raise ArtifactVaultError(
                f"Refusing to open protected application database: {db_url}"
            )
        if not db_url.startswith("sqlite:///"):
            raise ArtifactVaultError(
                f"Unsupported DATABASE_URL for SQLite governance storage: {db_url}"
            )
        resolved = db_url[len("sqlite:///") :]
        if resolved == ":memory:" and settings.is_production:
            raise ArtifactVaultError(
                "SQLite ':memory:' DATABASE_URL is prohibited in production."
            )
        if is_forbidden_db_path(resolved):
            raise ArtifactVaultError(
                f"Refusing to open protected application database: {resolved}"
            )
        return resolved

    return ":memory:"


def _assert_no_secrets(payload: Any, *, field_path: str = "root") -> None:
    """Fail closed if artifact metadata/evidence appears to contain credentials."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            lower_key = str(key).strip().lower()
            if lower_key in _SENSITIVE_FIELD_NAMES and value not in (None, "", []):
                raise ArtifactVaultError(
                    f"Refusing to persist sensitive field '{field_path}.{key}' "
                    "in artifact vault."
                )
            _assert_no_secrets(value, field_path=f"{field_path}.{key}")
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            _assert_no_secrets(item, field_path=f"{field_path}[{idx}]")
    elif isinstance(payload, str):
        for pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(payload):
                raise ArtifactVaultError(
                    f"Refusing to persist credential-like token at '{field_path}'."
                )


class SqliteArtifactVault:
    """Content-addressed, immutable SQLite vault for patch artifacts."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._db_target = resolve_vault_db_path(db_path)
        self._is_memory = self._db_target == ":memory:"
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = None

        if self._is_memory:
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row
            self._init_schema(self._mem_conn)
        else:
            path_obj = Path(self._db_target)
            path_obj.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            try:
                self._init_schema(conn)
            finally:
                conn.close()

    @property
    def db_target(self) -> str:
        """Return resolved SQLite target path (or ``:memory:``)."""
        return self._db_target

    def shared_memory_handle(
        self,
    ) -> tuple[sqlite3.Connection, threading.Lock] | None:
        """Return shared connection and lock when operating in-memory."""
        if self._is_memory and self._mem_conn is not None:
            return (self._mem_conn, self._lock)
        return None

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                raise ArtifactVaultError("In-memory SQLite vault is not initialized.")
            return self._mem_conn
        conn = sqlite3.connect(self._db_target, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            conn.execute("PRAGMA foreign_keys=ON")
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
                CREATE TABLE IF NOT EXISTS artifact_vault (
                    artifact_id TEXT PRIMARY KEY,
                    repository_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    artifact_version INTEGER NOT NULL CHECK (artifact_version >= 1),
                    artifact_type TEXT NOT NULL,
                    patch_bytes BLOB NOT NULL,
                    patch_sha256 TEXT NOT NULL,
                    plan_id TEXT,
                    plan_hash TEXT,
                    generation_id TEXT,
                    repair_id TEXT,
                    evidence_json TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    provenance_json TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    allowed_readers_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (repository_id, candidate_id, artifact_version)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_artifact_vault_repo_candidate
                ON artifact_vault (repository_id, candidate_id, artifact_version DESC)
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_artifact_vault_immutable_update
                BEFORE UPDATE ON artifact_vault
                BEGIN
                    SELECT RAISE(ABORT, 'artifact_vault records are immutable');
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_artifact_vault_immutable_delete
                BEFORE DELETE ON artifact_vault
                BEGIN
                    SELECT RAISE(ABORT, 'artifact_vault records are immutable');
                END
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, name, applied_at)
                VALUES (1, 'artifact_vault_v1', ?)
                """,
                (datetime.now(UTC).isoformat(),),
            )
            conn.commit()

    def store_patch_artifact(
        self,
        *,
        repository_id: str,
        candidate_id: str,
        patch_content: str,
        artifact_type: ArtifactType = ArtifactType.PATCH,
        evidence: ArtifactEvidence | dict[str, Any] | None = None,
        provenance: ArtifactProvenance | None = None,
        owner_id: str = "system-orchestrator",
        allowed_readers: list[str] | None = None,
        artifact_version: int | None = None,
    ) -> StoredArtifact:
        """Persist an immutable patch artifact and its verified evidence."""
        clean_repo = repository_id.strip()
        clean_cand = candidate_id.strip()
        clean_owner = owner_id.strip() or "system-orchestrator"
        if not clean_repo or not clean_cand:
            raise ArtifactVaultError(
                "repository_id and candidate_id are required to store an artifact."
            )

        if not isinstance(patch_content, str) or not patch_content.strip():
            raise ArtifactMismatchError(
                "Cannot store empty patch content in artifact vault."
            )

        patch_bytes = patch_content.encode("utf-8")
        patch_sha256 = compute_bytes_sha256(patch_bytes)

        evidence_model = (
            evidence
            if isinstance(evidence, ArtifactEvidence)
            else ArtifactEvidence.model_validate(evidence or {})
        )
        evidence_payload = evidence_model.model_dump(mode="json")
        _assert_no_secrets(evidence_payload, field_path="evidence")
        evidence_digest = compute_json_sha256(evidence_payload)
        evidence_json = json.dumps(
            evidence_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )

        prov_model = provenance or ArtifactProvenance(
            source_stage=artifact_type.value,
            created_by=clean_owner,
        )
        prov_payload = prov_model.model_dump(mode="json")
        _assert_no_secrets(prov_payload, field_path="provenance")
        prov_json = json.dumps(
            prov_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )

        readers = sorted(
            {r.strip() for r in (allowed_readers or []) if r and r.strip()}
        )
        readers_json = json.dumps(readers)
        created_at = datetime.now(UTC).isoformat()

        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if artifact_version is None:
                        row = conn.execute(
                            """
                            SELECT COALESCE(MAX(artifact_version), 0) AS max_ver
                            FROM artifact_vault
                            WHERE repository_id = ? AND candidate_id = ?
                            """,
                            (clean_repo, clean_cand),
                        ).fetchone()
                        resolved_version = int(row["max_ver"]) + 1
                    else:
                        if artifact_version < 1:
                            raise ArtifactVaultError("artifact_version must be >= 1.")
                        resolved_version = artifact_version
                        existing = conn.execute(
                            """
                            SELECT artifact_id, patch_sha256, evidence_digest
                            FROM artifact_vault
                            WHERE repository_id = ?
                              AND candidate_id = ?
                              AND artifact_version = ?
                            """,
                            (clean_repo, clean_cand, resolved_version),
                        ).fetchone()
                        if existing is not None:
                            if hmac.compare_digest(
                                str(existing["patch_sha256"]), patch_sha256
                            ) and hmac.compare_digest(
                                str(existing["evidence_digest"]), evidence_digest
                            ):
                                conn.rollback()
                                return self.get_artifact(
                                    repository_id=clean_repo,
                                    artifact_id=str(existing["artifact_id"]),
                                    expected_patch_hash=patch_sha256,
                                )
                            raise ArtifactVaultError(
                                f"Immutable artifact conflict for '{clean_repo}/"
                                f"{clean_cand}' version {resolved_version}."
                            )

                    identity_digest = compute_json_sha256(
                        {
                            "repository_id": clean_repo,
                            "candidate_id": clean_cand,
                            "artifact_version": resolved_version,
                            "patch_sha256": patch_sha256,
                            "evidence_digest": evidence_digest,
                        }
                    )
                    artifact_id = f"art-{identity_digest[:32]}"

                    conn.execute(
                        """
                        INSERT INTO artifact_vault (
                            artifact_id,
                            repository_id,
                            candidate_id,
                            artifact_version,
                            artifact_type,
                            patch_bytes,
                            patch_sha256,
                            plan_id,
                            plan_hash,
                            generation_id,
                            repair_id,
                            evidence_json,
                            evidence_digest,
                            provenance_json,
                            owner_id,
                            allowed_readers_json,
                            created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            artifact_id,
                            clean_repo,
                            clean_cand,
                            resolved_version,
                            artifact_type.value,
                            patch_bytes,
                            patch_sha256,
                            evidence_model.plan_id,
                            evidence_model.plan_hash,
                            evidence_model.generation_id,
                            evidence_model.repair_id,
                            evidence_json,
                            evidence_digest,
                            prov_json,
                            clean_owner,
                            readers_json,
                            created_at,
                        ),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            if not self._is_memory:
                conn.close()

        return StoredArtifact(
            artifact_id=artifact_id,
            repository_id=clean_repo,
            candidate_id=clean_cand,
            artifact_version=resolved_version,
            artifact_type=artifact_type,
            patch_bytes=patch_bytes,
            patch_sha256=patch_sha256,
            plan_id=evidence_model.plan_id,
            plan_hash=evidence_model.plan_hash,
            generation_id=evidence_model.generation_id,
            repair_id=evidence_model.repair_id,
            evidence=evidence_model,
            evidence_digest=evidence_digest,
            provenance=prov_model,
            owner_id=clean_owner,
            allowed_readers=readers,
            created_at=created_at,
        )

    def get_artifact(
        self,
        *,
        repository_id: str,
        artifact_id: str | None = None,
        candidate_id: str | None = None,
        artifact_version: int | None = None,
        expected_patch_hash: str | None = None,
        actor: UserIdentity | None = None,
    ) -> StoredArtifact:
        """Retrieve and cryptographically verify an artifact from the vault."""
        clean_repo = repository_id.strip()
        if not clean_repo:
            raise ArtifactVaultError(
                "repository_id is required when retrieving from artifact vault."
            )

        conn = self._connect()
        try:
            with self._lock:
                if artifact_id is not None:
                    row = conn.execute(
                        "SELECT * FROM artifact_vault WHERE artifact_id = ?",
                        (artifact_id.strip(),),
                    ).fetchone()
                elif candidate_id is not None:
                    if artifact_version is not None:
                        row = conn.execute(
                            """
                            SELECT * FROM artifact_vault
                            WHERE repository_id = ?
                              AND candidate_id = ?
                              AND artifact_version = ?
                            """,
                            (clean_repo, candidate_id.strip(), artifact_version),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            """
                            SELECT * FROM artifact_vault
                            WHERE repository_id = ? AND candidate_id = ?
                            ORDER BY artifact_version DESC
                            LIMIT 1
                            """,
                            (clean_repo, candidate_id.strip()),
                        ).fetchone()
                else:
                    raise ArtifactVaultError(
                        "Either artifact_id or candidate_id must be provided."
                    )
        finally:
            if not self._is_memory:
                conn.close()

        if row is None:
            raise ArtifactVaultError("Requested artifact was not found in vault.")

        # 1. Repository / tenant isolation
        if str(row["repository_id"]) != clean_repo:
            raise ArtifactVaultError(
                "Artifact repository mismatch: cross-repository access is prohibited."
            )

        # 2. Actor access control check
        readers = list(json.loads(str(row["allowed_readers_json"])))
        owner_id = str(row["owner_id"])
        if actor is not None:
            if not actor.is_authenticated:
                raise IdentityVerificationError(
                    f"Actor '{actor.actor_id}' is not authenticated."
                )
            # Only non-OIDC system ADMIN bypasses per-repo ACLs; external OIDC
            # identities (including Keycloak administrator) and all other roles
            # must hold explicit repository read permission.
            is_local_admin = (
                actor.auth_provider != "keycloak" and ApprovalRole.ADMIN in actor.roles
            )
            if not is_local_admin and not actor.has_repo_permission(
                clean_repo, RepositoryPermission.READ
            ):
                raise RepositoryPermissionError(
                    f"Actor '{actor.actor_id}' is not authorized for repository "
                    f"'{clean_repo}'."
                )

        # 3. Byte-level UTF-8 + SHA-256 + Evidence integrity verification
        raw_bytes = bytes(row["patch_bytes"])
        try:
            decoded_patch = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ArtifactMismatchError(
                f"Stored artifact '{row['artifact_id']}' contains invalid UTF-8."
            ) from exc

        stored_hash = str(row["patch_sha256"]).lower()
        verify_patch_integrity(decoded_patch, stored_hash)
        if expected_patch_hash is not None:
            verify_patch_integrity(decoded_patch, expected_patch_hash)

        evidence_payload = json.loads(str(row["evidence_json"]))
        evidence_model = ArtifactEvidence.model_validate(evidence_payload)
        recomputed_evidence_digest = compute_json_sha256(
            evidence_model.model_dump(mode="json")
        )
        stored_evidence_digest = str(row["evidence_digest"]).lower()
        if not hmac.compare_digest(recomputed_evidence_digest, stored_evidence_digest):
            raise ArtifactMismatchError(
                f"Evidence digest tampering detected for artifact "
                f"'{row['artifact_id']}'."
            )

        prov_model = ArtifactProvenance.model_validate(
            json.loads(str(row["provenance_json"]))
        )

        return StoredArtifact(
            artifact_id=str(row["artifact_id"]),
            repository_id=clean_repo,
            candidate_id=str(row["candidate_id"]),
            artifact_version=int(row["artifact_version"]),
            artifact_type=ArtifactType(str(row["artifact_type"])),
            patch_bytes=raw_bytes,
            patch_sha256=stored_hash,
            plan_id=row["plan_id"],
            plan_hash=row["plan_hash"],
            generation_id=row["generation_id"],
            repair_id=row["repair_id"],
            evidence=evidence_model,
            evidence_digest=stored_evidence_digest,
            provenance=prov_model,
            owner_id=owner_id,
            allowed_readers=readers,
            created_at=str(row["created_at"]),
        )
