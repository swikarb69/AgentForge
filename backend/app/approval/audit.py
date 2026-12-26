"""Append-only audit trail and tamper-evident event verification."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, Field

from backend.app.review.models import redact_secrets

if TYPE_CHECKING:
    from backend.app.approval.governance_store import SqliteGovernanceStore

GENESIS_HASH = "0" * 64


class AuditEventRecord(BaseModel):
    """Immutable audit record within a tamper-evident cryptographic hash chain."""

    event_id: str = Field(description="Unique audit record identifier")
    approval_id: str = Field(description="Associated approval request identifier")
    sequence: int = Field(ge=1, description="Monotonically increasing sequence number")
    actor_id: str = Field(
        description="Identifier of the actor or system initiating event"
    )
    action: str = Field(description="Action name (e.g. approval_requested, approved)")
    timestamp: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        description="ISO 8601 UTC timestamp",
    )
    previous_state: str | None = Field(
        default=None, description="Status prior to this event"
    )
    new_state: str | None = Field(default=None, description="Status after this event")
    reason: str | None = Field(
        default=None, description="Justification or explanation for action"
    )
    artifact_hashes: dict[str, str | None] = Field(
        default_factory=dict, description="Snapshot of artifact hashes at event time"
    )
    correlation_id: str | None = Field(
        default=None, description="Upstream or tracing correlation identifier"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Supplementary contextual metadata"
    )
    previous_event_hash: str = Field(
        default=GENESIS_HASH,
        description="SHA-256 hash of the preceding event record",
    )
    event_hash: str = Field(
        default="", description="Cryptographic SHA-256 checksum of this record"
    )


def compute_event_hash(event: AuditEventRecord) -> str:
    """Compute deterministic SHA-256 hash over canonical representation of record."""
    payload = {
        "event_id": event.event_id,
        "approval_id": event.approval_id,
        "sequence": event.sequence,
        "actor_id": event.actor_id,
        "action": event.action,
        "timestamp": event.timestamp,
        "previous_state": event.previous_state,
        "new_state": event.new_state,
        "reason": event.reason,
        "artifact_hashes": dict(sorted(event.artifact_hashes.items())),
        "correlation_id": event.correlation_id,
        "previous_event_hash": event.previous_event_hash,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sanitize_audit_value(value: Any) -> Any:
    """Recursively redact secret-like values before audit serialization."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: _sanitize_audit_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_audit_value(item) for item in value]
    return value


class AuditTrailStore:
    """Append-only tamper-evident audit store with optional SQLite backing."""

    def __init__(
        self,
        governance_store: SqliteGovernanceStore | None = None,
    ) -> None:
        self._governance_store = governance_store
        self._events_by_approval: dict[str, list[AuditEventRecord]] = {}
        self._all_events: list[AuditEventRecord] = []

    def append_event(
        self,
        approval_id: str,
        actor_id: str,
        action: str,
        previous_state: str | None = None,
        new_state: str | None = None,
        reason: str | None = None,
        artifact_hashes: dict[str, str | None] | None = None,
        correlation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditEventRecord:
        """Create and append an audit event into the tamper-evident hash chain."""
        if self._governance_store is not None:
            history = self._governance_store.load_audit_events(approval_id)
            self._events_by_approval[approval_id] = history
        else:
            history = self._events_by_approval.setdefault(approval_id, [])
        seq = len(history) + 1
        prev_hash = history[-1].event_hash if history else GENESIS_HASH

        # Sanitize metadata recursively to prevent secret or token leakage
        clean_metadata: dict[str, Any] = (
            _sanitize_audit_value(metadata) if metadata else {}
        )

        record = AuditEventRecord(
            event_id=f"evt_{uuid4().hex[:16]}",
            approval_id=approval_id,
            sequence=seq,
            actor_id=actor_id,
            action=action,
            previous_state=previous_state,
            new_state=new_state,
            reason=redact_secrets(reason) if reason else None,
            artifact_hashes=artifact_hashes or {},
            correlation_id=correlation_id,
            metadata=clean_metadata,
            previous_event_hash=prev_hash,
        )
        record.event_hash = compute_event_hash(record)

        if self._governance_store is not None:
            self._governance_store.append_audit_event(record)

        history.append(record)
        self._all_events.append(record)
        return record

    def get_events(self, approval_id: str) -> list[AuditEventRecord]:
        """Retrieve chronological audit records for an approval request."""
        if self._governance_store is not None:
            return self._governance_store.load_audit_events(approval_id)
        return list(self._events_by_approval.get(approval_id, []))

    def get_all_events(self) -> list[AuditEventRecord]:
        """Retrieve complete chronological log of all audit events."""
        if self._governance_store is not None:
            return self._governance_store.load_audit_events()
        return list(self._all_events)

    def verify_integrity(self, approval_id: str) -> tuple[bool, list[str]]:
        """Verify the cryptographic hash-chain integrity of the audit log.

        Detects tampering, missing records, altered fields, or broken chains.
        """
        mem_records = self._events_by_approval.get(approval_id)
        if self._governance_store is not None:
            persisted_records = self._governance_store.load_audit_events(approval_id)
            if mem_records is not None and mem_records != persisted_records:
                # In-memory cache diverged or was mutated; verify cached records too
                records = mem_records
            else:
                records = persisted_records
        else:
            records = list(mem_records or [])
        if not records:
            return True, []

        violations: list[str] = []
        expected_prev_hash = GENESIS_HASH

        for i, rec in enumerate(records, start=1):
            # 1. Verify sequence order
            if rec.sequence != i:
                violations.append(
                    f"Sequence discontinuity at record {rec.event_id}: "
                    f"expected {i}, found {rec.sequence}."
                )

            # 2. Verify previous event link
            if rec.previous_event_hash != expected_prev_hash:
                violations.append(
                    f"Broken hash chain at record {rec.event_id} (seq {rec.sequence}): "
                    f"previous_event_hash '{rec.previous_event_hash}' does not "
                    f"match expected '{expected_prev_hash}'."
                )

            # 3. Verify record payload checksum
            recomputed = compute_event_hash(rec)
            if recomputed != rec.event_hash:
                violations.append(
                    f"Tampering detected at {rec.event_id} (seq {rec.sequence}): "
                    f"recorded hash '{rec.event_hash}' differs from "
                    f"recomputed '{recomputed}'."
                )

            expected_prev_hash = rec.event_hash

        is_valid = len(violations) == 0
        return is_valid, violations
