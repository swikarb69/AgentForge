"""Durable versioned SQLite persistence for service runtime histories.

Stores generation results, verification reports, debugging repair sessions
(with foreign-keyed attempt rows), and review reports inside the unified
SQLite governance database using explicit schema-versioned JSON envelopes,
secret redaction, optimistic concurrency checks, and disk-referenced patch
deduplication for large artifacts.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

_ENVELOPE_SCHEMA_VERSION = 1
_LARGE_PATCH_THRESHOLD_BYTES = 16_384

_ALLOWLISTED_MODELS: dict[str, tuple[str, str]] = {
    "GenerationResult": ("backend.app.generation.models", "GenerationResult"),
    "VerificationReport": ("backend.app.execution.models", "VerificationReport"),
    "RepairResult": ("backend.app.debugging.models", "RepairResult"),
    "RepairAttempt": ("backend.app.debugging.models", "RepairAttempt"),
    "ReviewReport": ("backend.app.review.models", "ReviewReport"),
}

_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "gemini_api_key",
        "openai_api_key",
        "github_token",
        "secret",
        "secret_key",
        "password",
        "authorization",
        "broker_auth_token",
        "private_key",
        "client_secret",
        "access_token",
        "refresh_token",
        "id_token",
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"ghp_[0-9A-Za-z]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"github_pat_[0-9A-Za-z_]{20,}"), "[REDACTED_GITHUB_PAT]"),
    (re.compile(r"sk-[0-9A-Za-z_-]{16,}"), "[REDACTED_API_KEY]"),
    (
        re.compile(r"Bearer\s+[0-9A-Za-z._-]{16,}", re.IGNORECASE),
        "Bearer [REDACTED]",
    ),
    (
        re.compile(
            r"(?i)(password|passwd|secret|token|api_key)\s*[=:]\s*([^\s,;'\"]+)"
        ),
        r"\1=[REDACTED]",
    ),
)


class ServiceHistoryError(Exception):
    """Base error raised on durable service history corruption or conflicts."""


class ServiceHistoryConflictError(ServiceHistoryError):
    """Raised when an optimistic concurrency or ownership check fails."""


def _redact_string(text: str) -> str:
    """Scrub secret-looking tokens or credential assignments from text."""
    scrubbed = text
    for pattern, repl in _SECRET_PATTERNS:
        scrubbed = pattern.sub(repl, scrubbed)
    return scrubbed


def _sanitize_payload(value: Any, *, preserve_code_keys: bool = True) -> Any:
    """Recursively sanitize persisted payloads without mutating source code fields."""
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, list):
        return [
            _sanitize_payload(item, preserve_code_keys=preserve_code_keys)
            for item in value
        ]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.strip().lower() in _SENSITIVE_KEYS:
                cleaned[key_str] = "[REDACTED]" if v not in (None, "") else v
            elif preserve_code_keys and key_str in {
                "content",
                "patch_content",
                "final_patch",
            }:
                cleaned[key_str] = v
            else:
                cleaned[key_str] = _sanitize_payload(
                    v, preserve_code_keys=preserve_code_keys
                )
        return cleaned
    return value


def _resolve_model(type_tag: str) -> type[BaseModel]:
    target = _ALLOWLISTED_MODELS.get(type_tag)
    if target is None:
        raise ServiceHistoryError(f"Unknown service history model tag '{type_tag}'.")
    mod = importlib.import_module(target[0])
    cls = getattr(mod, target[1])
    if not isinstance(cls, type) or not issubclass(cls, BaseModel):
        raise ServiceHistoryError(f"Invalid model class for '{type_tag}'.")
    return cls


def _encode_envelope(
    model: BaseModel,
    type_tag: str,
    *,
    extra_meta: dict[str, Any] | None = None,
    payload_override: dict[str, Any] | None = None,
) -> str:
    raw_data = (
        payload_override
        if payload_override is not None
        else model.model_dump(mode="json")
    )
    sanitized = _sanitize_payload(raw_data)
    envelope: dict[str, Any] = {
        "__af_type__": type_tag,
        "__af_schema__": _ENVELOPE_SCHEMA_VERSION,
        "data": sanitized,
    }
    if extra_meta:
        envelope["meta"] = extra_meta
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=True)


def _decode_envelope(
    raw_json: str, expected_tag: str
) -> tuple[BaseModel, dict[str, Any]]:
    try:
        parsed = json.loads(raw_json)
    except Exception as exc:
        raise ServiceHistoryError(
            f"Corrupted JSON in durable {expected_tag} record."
        ) from exc

    if not isinstance(parsed, dict):
        raise ServiceHistoryError(
            f"Expected JSON object for durable {expected_tag} record."
        )
    allowed = {"__af_type__", "__af_schema__", "data", "meta"}
    extra_keys = set(parsed.keys()) - allowed
    if extra_keys:
        raise ServiceHistoryError(
            f"Unexpected envelope keys {sorted(extra_keys)} in {expected_tag}."
        )
    if parsed.get("__af_type__") != expected_tag:
        raise ServiceHistoryError(
            f"Type mismatch in durable {expected_tag} record: "
            f"{parsed.get('__af_type__')!r}"
        )
    if parsed.get("__af_schema__") != _ENVELOPE_SCHEMA_VERSION:
        raise ServiceHistoryError(
            f"Unsupported schema version {parsed.get('__af_schema__')!r} "
            f"for {expected_tag}."
        )
    payload = parsed.get("data")
    if not isinstance(payload, dict):
        raise ServiceHistoryError(
            f"Malformed payload for durable {expected_tag} record."
        )

    meta = parsed.get("meta")
    if meta is not None and not isinstance(meta, dict):
        raise ServiceHistoryError(
            f"Malformed envelope metadata for durable {expected_tag} record."
        )

    model_cls = _resolve_model(expected_tag)
    try:
        model = model_cls.model_validate(payload)
    except Exception as exc:
        raise ServiceHistoryError(
            f"Validation failed for durable {expected_tag} record: {exc}"
        ) from exc
    return model, (meta or {})


def init_service_history_schema(conn: sqlite3.Connection) -> None:
    """Create Migration v5 durable service history tables and indexes idempotently."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS generation_history (
            generation_id TEXT PRIMARY KEY,
            repository_id TEXT NOT NULL,
            status TEXT NOT NULL,
            provider_type TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            patch_file_path TEXT,
            owner_actor_id TEXT,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_generation_history_repo_created
        ON generation_history (repository_id, created_at DESC)
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS execution_reports (
            execution_id TEXT PRIMARY KEY,
            repository_id TEXT NOT NULL,
            generation_id TEXT,
            status TEXT NOT NULL,
            verification_passed INTEGER NOT NULL CHECK (verification_passed IN (0, 1)),
            schema_version INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            owner_actor_id TEXT,
            report_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_execution_reports_repo_created
        ON execution_reports (repository_id, created_at DESC)
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS debugging_repairs (
            repair_id TEXT PRIMARY KEY,
            repository_id TEXT NOT NULL,
            initial_execution_id TEXT NOT NULL,
            current_state TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            owner_actor_id TEXT,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_debugging_repairs_repo_created
        ON debugging_repairs (repository_id, created_at DESC)
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS debugging_repair_attempts (
            repair_id TEXT NOT NULL,
            attempt_number INTEGER NOT NULL,
            execution_id TEXT,
            attempt_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (repair_id, attempt_number),
            FOREIGN KEY (repair_id)
                REFERENCES debugging_repairs(repair_id)
                ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS review_reports (
            review_id TEXT PRIMARY KEY,
            repository_id TEXT NOT NULL,
            secondary_repo_id TEXT,
            status TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            owner_actor_id TEXT,
            report_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_review_reports_repo_created
        ON review_reports (repository_id, created_at DESC)
        """
    )

    conn.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, name, applied_at)
        VALUES (5, 'governance_store_v5_service_histories', ?)
        """,
        (datetime.now(UTC).isoformat(),),
    )


def _begin_immediate(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def _upsert_resource_ownership_in_tx(
    conn: sqlite3.Connection,
    *,
    resource_type: str,
    resource_id: str,
    repository_ref: str,
    secondary_repo_ref: str | None = None,
    owner_actor_id: str | None = None,
) -> None:
    existing = conn.execute(
        """
        SELECT repository_ref, secondary_repo_ref
        FROM resource_ownership
        WHERE resource_type = ? AND resource_id = ?
        """,
        (resource_type, resource_id),
    ).fetchone()
    if existing is not None:
        if str(existing["repository_ref"]) != repository_ref or (
            secondary_repo_ref is not None
            and existing["secondary_repo_ref"] not in (None, secondary_repo_ref)
        ):
            raise ServiceHistoryConflictError(
                f"Repository ownership conflict for '{resource_type}:{resource_id}'."
            )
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
            resource_type,
            resource_id,
            repository_ref,
            secondary_repo_ref,
            owner_actor_id,
            datetime.now(UTC).isoformat(),
        ),
    )


# ---------------------------------------------------------------------------
# Generation history persistence
# ---------------------------------------------------------------------------


def save_generation_sync(
    conn: sqlite3.Connection,
    result: Any,
    *,
    repository_id: str,
    owner_actor_id: str | None = None,
    expected_version: int | None = None,
) -> int:
    """Persist or update a GenerationResult atomically."""
    payload = result.model_dump(mode="json")
    extra_meta: dict[str, Any] = {}
    patch_path = getattr(result, "patch_file_path", None)
    patch_content = getattr(result, "patch_content", "") or ""
    if patch_content:
        patch_bytes = patch_content.encode("utf-8")
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()
        if (
            patch_path
            and len(patch_bytes) > _LARGE_PATCH_THRESHOLD_BYTES
            and Path(patch_path).is_file()
            and hashlib.sha256(Path(patch_path).read_bytes()).hexdigest() == patch_sha
        ):
            payload["patch_content"] = ""
            extra_meta["external_patch_sha256"] = patch_sha

    result_json = _encode_envelope(
        result,
        "GenerationResult",
        extra_meta=extra_meta or None,
        payload_override=payload,
    )
    now_iso = datetime.now(UTC).isoformat()
    created_at = getattr(result, "created_at", now_iso) or now_iso
    status_val = (
        result.status.value if hasattr(result.status, "value") else str(result.status)
    )

    _begin_immediate(conn)
    try:
        existing = conn.execute(
            """
            SELECT repository_id, version
            FROM generation_history
            WHERE generation_id = ?
            """,
            (result.generation_id,),
        ).fetchone()

        if existing is not None:
            if str(existing["repository_id"]) != repository_id:
                raise ServiceHistoryConflictError(
                    f"Generation '{result.generation_id}' belongs to a different repo."
                )
            cur_ver = int(existing["version"])
            if expected_version is not None and cur_ver != expected_version:
                raise ServiceHistoryConflictError(
                    f"Concurrent modification on generation '{result.generation_id}': "
                    f"expected version {expected_version}, found {cur_ver}."
                )
            new_version = cur_ver + 1
        else:
            if expected_version is not None and expected_version > 1:
                raise ServiceHistoryConflictError(
                    f"Expected version {expected_version} for non-existent "
                    f"generation '{result.generation_id}'."
                )
            new_version = 1

        _upsert_resource_ownership_in_tx(
            conn,
            resource_type="generation",
            resource_id=result.generation_id,
            repository_ref=repository_id,
            owner_actor_id=owner_actor_id,
        )

        conn.execute(
            """
            INSERT INTO generation_history (
                generation_id,
                repository_id,
                status,
                provider_type,
                schema_version,
                version,
                patch_file_path,
                owner_actor_id,
                result_json,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(generation_id) DO UPDATE SET
                status = excluded.status,
                provider_type = excluded.provider_type,
                version = excluded.version,
                patch_file_path = excluded.patch_file_path,
                result_json = excluded.result_json,
                updated_at = excluded.updated_at
            """,
            (
                result.generation_id,
                repository_id,
                status_val,
                str(result.provider_type),
                _ENVELOPE_SCHEMA_VERSION,
                new_version,
                str(patch_path) if patch_path else None,
                owner_actor_id,
                result_json,
                created_at,
                now_iso,
            ),
        )
        conn.commit()
        return new_version
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _hydrate_generation_row(row: sqlite3.Row) -> tuple[Any, str]:
    model, meta = _decode_envelope(str(row["result_json"]), "GenerationResult")
    if getattr(model, "generation_id", None) != str(row["generation_id"]):
        raise ServiceHistoryError("Generation ID mismatch in durable record.")

    ext_sha = meta.get("external_patch_sha256")
    if ext_sha:
        patch_path = row["patch_file_path"] or getattr(model, "patch_file_path", None)
        if not patch_path or not Path(str(patch_path)).is_file():
            gen_id = row["generation_id"]
            raise ServiceHistoryError(
                f"Missing external patch artifact for generation '{gen_id}'."
            )
        raw_bytes = Path(str(patch_path)).read_bytes()
        if hashlib.sha256(raw_bytes).hexdigest() != str(ext_sha):
            raise ServiceHistoryError(
                f"External patch checksum mismatch for generation "
                f"'{row['generation_id']}'."
            )
        model = model.model_copy(update={"patch_content": raw_bytes.decode("utf-8")})
    return model, str(row["repository_id"])


def get_generation_sync(
    conn: sqlite3.Connection, generation_id: str
) -> tuple[Any, str] | None:
    row = conn.execute(
        "SELECT * FROM generation_history WHERE generation_id = ?",
        (generation_id,),
    ).fetchone()
    if row is None:
        return None
    return _hydrate_generation_row(row)


def list_generations_sync(
    conn: sqlite3.Connection,
    *,
    repository_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[tuple[Any, str]]:
    if repository_id is not None:
        rows = conn.execute(
            """
            SELECT * FROM generation_history
            WHERE repository_id = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (repository_id, limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM generation_history
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [_hydrate_generation_row(r) for r in rows]


def delete_generation_sync(conn: sqlite3.Connection, generation_id: str) -> bool:
    _begin_immediate(conn)
    try:
        cur = conn.execute(
            "DELETE FROM generation_history WHERE generation_id = ?",
            (generation_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Execution report persistence
# ---------------------------------------------------------------------------


def save_execution_sync(
    conn: sqlite3.Connection,
    report: Any,
    *,
    repository_id: str,
    generation_id: str | None = None,
    owner_actor_id: str | None = None,
    expected_version: int | None = None,
) -> int:
    """Persist or update a sanitized VerificationReport atomically."""
    report_json = _encode_envelope(report, "VerificationReport")
    now_iso = datetime.now(UTC).isoformat()
    created_at = getattr(report, "created_at", now_iso) or now_iso
    exec_res = getattr(report, "execution_result", None)
    status_val = (
        exec_res.status.value
        if exec_res is not None and hasattr(exec_res.status, "value")
        else ("completed" if report.verification_passed else "failed")
    )

    _begin_immediate(conn)
    try:
        existing = conn.execute(
            """
            SELECT repository_id, version
            FROM execution_reports
            WHERE execution_id = ?
            """,
            (report.execution_id,),
        ).fetchone()

        if existing is not None:
            if str(existing["repository_id"]) != repository_id:
                raise ServiceHistoryConflictError(
                    f"Execution '{report.execution_id}' belongs to a different repo."
                )
            cur_ver = int(existing["version"])
            if expected_version is not None and cur_ver != expected_version:
                raise ServiceHistoryConflictError(
                    f"Concurrent modification on execution '{report.execution_id}': "
                    f"expected version {expected_version}, found {cur_ver}."
                )
            new_version = cur_ver + 1
        else:
            if expected_version is not None and expected_version > 1:
                raise ServiceHistoryConflictError(
                    f"Expected version {expected_version} for non-existent "
                    f"execution '{report.execution_id}'."
                )
            new_version = 1

        _upsert_resource_ownership_in_tx(
            conn,
            resource_type="execution",
            resource_id=report.execution_id,
            repository_ref=repository_id,
            owner_actor_id=owner_actor_id,
        )

        conn.execute(
            """
            INSERT INTO execution_reports (
                execution_id,
                repository_id,
                generation_id,
                status,
                verification_passed,
                schema_version,
                version,
                owner_actor_id,
                report_json,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(execution_id) DO UPDATE SET
                status = excluded.status,
                verification_passed = excluded.verification_passed,
                version = excluded.version,
                report_json = excluded.report_json,
                updated_at = excluded.updated_at
            """,
            (
                report.execution_id,
                repository_id,
                generation_id,
                status_val,
                1 if report.verification_passed else 0,
                _ENVELOPE_SCHEMA_VERSION,
                new_version,
                owner_actor_id,
                report_json,
                created_at,
                now_iso,
            ),
        )
        conn.commit()
        return new_version
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _hydrate_execution_row(row: sqlite3.Row) -> tuple[Any, str]:
    model, _ = _decode_envelope(str(row["report_json"]), "VerificationReport")
    if getattr(model, "execution_id", None) != str(row["execution_id"]):
        raise ServiceHistoryError("Execution ID mismatch in durable record.")
    return model, str(row["repository_id"])


def get_execution_sync(
    conn: sqlite3.Connection, execution_id: str
) -> tuple[Any, str] | None:
    row = conn.execute(
        "SELECT * FROM execution_reports WHERE execution_id = ?",
        (execution_id,),
    ).fetchone()
    if row is None:
        return None
    return _hydrate_execution_row(row)


def list_executions_sync(
    conn: sqlite3.Connection,
    *,
    repository_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[tuple[Any, str]]:
    if repository_id is not None:
        rows = conn.execute(
            """
            SELECT * FROM execution_reports
            WHERE repository_id = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (repository_id, limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM execution_reports
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [_hydrate_execution_row(r) for r in rows]


def delete_execution_sync(conn: sqlite3.Connection, execution_id: str) -> bool:
    _begin_immediate(conn)
    try:
        cur = conn.execute(
            "DELETE FROM execution_reports WHERE execution_id = ?",
            (execution_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Debugging & repair session persistence
# ---------------------------------------------------------------------------


def save_repair_sync(
    conn: sqlite3.Connection,
    result: Any,
    *,
    repository_id: str,
    owner_actor_id: str | None = None,
    expected_version: int | None = None,
) -> int:
    """Persist or update a RepairResult and its RepairAttempt history atomically."""
    result_json = _encode_envelope(result, "RepairResult")
    now_iso = datetime.now(UTC).isoformat()
    created_at = getattr(result, "started_at", now_iso) or now_iso
    state_val = (
        result.current_state.value
        if hasattr(result.current_state, "value")
        else str(result.current_state)
    )

    _begin_immediate(conn)
    try:
        existing = conn.execute(
            """
            SELECT repository_id, version
            FROM debugging_repairs
            WHERE repair_id = ?
            """,
            (result.repair_id,),
        ).fetchone()

        if existing is not None:
            if str(existing["repository_id"]) != repository_id:
                raise ServiceHistoryConflictError(
                    f"Repair '{result.repair_id}' belongs to a different repo."
                )
            cur_ver = int(existing["version"])
            if expected_version is not None and cur_ver != expected_version:
                raise ServiceHistoryConflictError(
                    f"Concurrent modification on repair '{result.repair_id}': "
                    f"expected version {expected_version}, found {cur_ver}."
                )
            new_version = cur_ver + 1
        else:
            if expected_version is not None and expected_version > 1:
                raise ServiceHistoryConflictError(
                    f"Expected version {expected_version} for non-existent "
                    f"repair '{result.repair_id}'."
                )
            new_version = 1

        _upsert_resource_ownership_in_tx(
            conn,
            resource_type="repair",
            resource_id=result.repair_id,
            repository_ref=repository_id,
            owner_actor_id=owner_actor_id,
        )

        conn.execute(
            """
            INSERT INTO debugging_repairs (
                repair_id,
                repository_id,
                initial_execution_id,
                current_state,
                schema_version,
                version,
                owner_actor_id,
                result_json,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repair_id) DO UPDATE SET
                current_state = excluded.current_state,
                version = excluded.version,
                result_json = excluded.result_json,
                updated_at = excluded.updated_at
            """,
            (
                result.repair_id,
                repository_id,
                str(result.initial_execution_id),
                state_val,
                _ENVELOPE_SCHEMA_VERSION,
                new_version,
                owner_actor_id,
                result_json,
                created_at,
                now_iso,
            ),
        )

        attempts = getattr(result, "attempts", []) or []
        conn.execute(
            "DELETE FROM debugging_repair_attempts WHERE repair_id = ?",
            (result.repair_id,),
        )
        for attempt in attempts:
            exec_report = getattr(attempt, "execution_report", None)
            attempt_exec_id = (
                getattr(exec_report, "execution_id", None)
                if exec_report is not None
                else None
            )
            attempt_json = _encode_envelope(attempt, "RepairAttempt")
            conn.execute(
                """
                INSERT INTO debugging_repair_attempts (
                    repair_id,
                    attempt_number,
                    execution_id,
                    attempt_json,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    result.repair_id,
                    int(attempt.attempt_number),
                    attempt_exec_id,
                    attempt_json,
                    now_iso,
                ),
            )

        conn.commit()
        return new_version
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _hydrate_repair_row(row: sqlite3.Row) -> tuple[Any, str]:
    model, _ = _decode_envelope(str(row["result_json"]), "RepairResult")
    if getattr(model, "repair_id", None) != str(row["repair_id"]):
        raise ServiceHistoryError("Repair ID mismatch in durable record.")
    return model, str(row["repository_id"])


def get_repair_sync(conn: sqlite3.Connection, repair_id: str) -> tuple[Any, str] | None:
    row = conn.execute(
        "SELECT * FROM debugging_repairs WHERE repair_id = ?",
        (repair_id,),
    ).fetchone()
    if row is None:
        return None
    return _hydrate_repair_row(row)


def get_repair_attempts_sync(
    conn: sqlite3.Connection, repair_id: str
) -> list[Any] | None:
    exists_row = conn.execute(
        "SELECT 1 FROM debugging_repairs WHERE repair_id = ?",
        (repair_id,),
    ).fetchone()
    if exists_row is None:
        return None
    rows = conn.execute(
        """
        SELECT attempt_json FROM debugging_repair_attempts
        WHERE repair_id = ?
        ORDER BY attempt_number ASC
        """,
        (repair_id,),
    ).fetchall()
    return [_decode_envelope(str(r["attempt_json"]), "RepairAttempt")[0] for r in rows]


def list_repairs_sync(
    conn: sqlite3.Connection,
    *,
    repository_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[tuple[Any, str]]:
    if repository_id is not None:
        rows = conn.execute(
            """
            SELECT * FROM debugging_repairs
            WHERE repository_id = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (repository_id, limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM debugging_repairs
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [_hydrate_repair_row(r) for r in rows]


def delete_repair_sync(conn: sqlite3.Connection, repair_id: str) -> bool:
    _begin_immediate(conn)
    try:
        cur = conn.execute(
            "DELETE FROM debugging_repairs WHERE repair_id = ?",
            (repair_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Review report persistence
# ---------------------------------------------------------------------------


def save_review_sync(
    conn: sqlite3.Connection,
    report: Any,
    *,
    repository_id: str,
    secondary_repo_id: str | None = None,
    owner_actor_id: str | None = None,
    expected_version: int | None = None,
) -> int:
    """Persist or update a ReviewReport atomically."""
    report_json = _encode_envelope(report, "ReviewReport")
    now_iso = datetime.now(UTC).isoformat()
    created_at = getattr(report, "generated_at", now_iso) or now_iso
    status_val = (
        report.status.value if hasattr(report.status, "value") else str(report.status)
    )

    _begin_immediate(conn)
    try:
        existing = conn.execute(
            """
            SELECT repository_id, secondary_repo_id, version
            FROM review_reports
            WHERE review_id = ?
            """,
            (report.review_id,),
        ).fetchone()

        if existing is not None:
            if str(existing["repository_id"]) != repository_id:
                raise ServiceHistoryConflictError(
                    f"Review '{report.review_id}' belongs to a different repo."
                )
            cur_ver = int(existing["version"])
            if expected_version is not None and cur_ver != expected_version:
                raise ServiceHistoryConflictError(
                    f"Concurrent modification on review '{report.review_id}': "
                    f"expected version {expected_version}, found {cur_ver}."
                )
            new_version = cur_ver + 1
        else:
            if expected_version is not None and expected_version > 1:
                raise ServiceHistoryConflictError(
                    f"Expected version {expected_version} for non-existent "
                    f"review '{report.review_id}'."
                )
            new_version = 1

        _upsert_resource_ownership_in_tx(
            conn,
            resource_type="review",
            resource_id=report.review_id,
            repository_ref=repository_id,
            secondary_repo_ref=secondary_repo_id,
            owner_actor_id=owner_actor_id,
        )

        conn.execute(
            """
            INSERT INTO review_reports (
                review_id,
                repository_id,
                secondary_repo_id,
                status,
                schema_version,
                version,
                owner_actor_id,
                report_json,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(review_id) DO UPDATE SET
                status = excluded.status,
                version = excluded.version,
                report_json = excluded.report_json,
                updated_at = excluded.updated_at
            """,
            (
                report.review_id,
                repository_id,
                secondary_repo_id,
                status_val,
                _ENVELOPE_SCHEMA_VERSION,
                new_version,
                owner_actor_id,
                report_json,
                created_at,
                now_iso,
            ),
        )
        conn.commit()
        return new_version
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _hydrate_review_row(row: sqlite3.Row) -> tuple[Any, list[str]]:
    model, _ = _decode_envelope(str(row["report_json"]), "ReviewReport")
    if getattr(model, "review_id", None) != str(row["review_id"]):
        raise ServiceHistoryError("Review ID mismatch in durable record.")
    repos = [str(row["repository_id"])]
    sec = row["secondary_repo_id"]
    if sec and str(sec) not in repos:
        repos.append(str(sec))
    return model, repos


def get_review_sync(
    conn: sqlite3.Connection, review_id: str
) -> tuple[Any, list[str]] | None:
    row = conn.execute(
        "SELECT * FROM review_reports WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    if row is None:
        return None
    return _hydrate_review_row(row)


def list_reviews_sync(
    conn: sqlite3.Connection,
    *,
    repository_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[tuple[Any, list[str]]]:
    if repository_id is not None:
        rows = conn.execute(
            """
            SELECT * FROM review_reports
            WHERE repository_id = ? OR secondary_repo_id = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (repository_id, repository_id, limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM review_reports
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [_hydrate_review_row(r) for r in rows]


def delete_review_sync(conn: sqlite3.Connection, review_id: str) -> bool:
    _begin_immediate(conn)
    try:
        cur = conn.execute(
            "DELETE FROM review_reports WHERE review_id = ?",
            (review_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def prune_histories_sync(
    conn: sqlite3.Connection, *, older_than_iso: str
) -> dict[str, int]:
    """Delete service history rows created before older_than_iso atomically."""
    _begin_immediate(conn)
    try:
        counts = {
            "generations": int(
                conn.execute(
                    "DELETE FROM generation_history WHERE created_at < ?",
                    (older_than_iso,),
                ).rowcount
            ),
            "executions": int(
                conn.execute(
                    "DELETE FROM execution_reports WHERE created_at < ?",
                    (older_than_iso,),
                ).rowcount
            ),
            "repairs": int(
                conn.execute(
                    "DELETE FROM debugging_repairs WHERE created_at < ?",
                    (older_than_iso,),
                ).rowcount
            ),
            "reviews": int(
                conn.execute(
                    "DELETE FROM review_reports WHERE created_at < ?",
                    (older_than_iso,),
                ).rowcount
            ),
        }
        conn.commit()
        return counts
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Shared cache-coherence & store-resolution helpers for service facades
# ---------------------------------------------------------------------------


def resolve_service_history_store(
    *,
    explicit_store: Any | None = None,
    configured_store: Any | None = None,
    db_path: str | Path | None = None,
) -> tuple[Any | None, Any | None]:
    """Resolve active SQLite history store and optionally initialize cacheable default.

    Returns ``(active_store, newly_created_configured_store)``.
    """
    if explicit_store is not None:
        return explicit_store, configured_store
    if configured_store is not None:
        return configured_store, configured_store

    from backend.app.approval.governance_store import SqliteGovernanceStore
    from backend.app.core.config import settings

    if db_path is not None:
        created = SqliteGovernanceStore(db_path=db_path)
        return created, created
    if settings.STORAGE_BACKEND == "sqlite" or settings.is_production:
        created = SqliteGovernanceStore()
        return created, created
    return None, None


def read_through_durable_record[T](
    record_id: str,
    *,
    cache: dict[str, T],
    persisted_ids: set[str],
    deleted_ids: set[str],
    db_getter: Callable[[str], T | None],
) -> T | None:
    """Read authoritatively from SQLite, preserving unpersisted test fixtures."""
    persisted = db_getter(record_id)
    if persisted is not None:
        cache[record_id] = persisted
        persisted_ids.add(record_id)
        deleted_ids.discard(record_id)
        return persisted
    if record_id in persisted_ids or record_id in deleted_ids:
        cache.pop(record_id, None)
        persisted_ids.discard(record_id)
        return None
    return cache.get(record_id)


def list_through_durable_records[T](
    *,
    cache: dict[str, T],
    persisted_ids: set[str],
    deleted_ids: set[str],
    db_lister: Callable[[], list[T]],
    key_fn: Callable[[T], str],
    mem_filter_fn: Callable[[T], bool] | None = None,
    evict_stale: bool = True,
) -> list[T]:
    """List authoritatively from SQLite while retaining unpersisted RAM fixtures."""
    db_items = db_lister()
    seen_db_ids: set[str] = set()
    for item in db_items:
        item_id = key_fn(item)
        seen_db_ids.add(item_id)
        cache[item_id] = item
        persisted_ids.add(item_id)
        deleted_ids.discard(item_id)

    if evict_stale:
        for gone_id in list(persisted_ids - seen_db_ids):
            cache.pop(gone_id, None)
            persisted_ids.discard(gone_id)

    results = list(db_items)
    for mem_id, mem_item in list(cache.items()):
        if (
            mem_id not in seen_db_ids
            and mem_id not in persisted_ids
            and mem_id not in deleted_ids
        ):
            if mem_filter_fn is None or mem_filter_fn(mem_item):
                results.append(mem_item)
    return results
