"""Cryptographic patch integrity computation and verification helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

from backend.app.approval.exceptions import ArtifactMismatchError

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def compute_bytes_sha256(data: bytes) -> str:
    """Compute lowercase SHA-256 hex digest of exact raw bytes."""
    return hashlib.sha256(data).hexdigest().lower()


def compute_patch_sha256(patch_content: str) -> str:
    """Compute lowercase SHA-256 hex digest of exact UTF-8 patch content."""
    return hashlib.sha256(patch_content.encode("utf-8")).hexdigest().lower()


def compute_json_sha256(payload: Any) -> str:
    """Compute deterministic SHA-256 digest of a JSON-serializable structure."""
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest().lower()


def verify_patch_integrity(
    patch_content: str | None,
    expected_patch_hash: str | None,
) -> str:
    """Verify exact patch content against approved SHA-256 binding.

    Never modifies or normalizes ``patch_content`` prior to hashing.
    Returns the verified 64-character lowercase SHA-256 hex digest.
    Raises ``ArtifactMismatchError`` on missing, empty, malformed, or
    mismatched inputs.
    """
    if not isinstance(expected_patch_hash, str):
        raise ArtifactMismatchError(
            "Approved artifact binding is missing a valid SHA-256 patch_hash."
        )

    cleaned_expected = expected_patch_hash.strip().lower()
    if not _HEX_64_RE.match(cleaned_expected):
        raise ArtifactMismatchError(
            "Approved artifact binding contains a malformed SHA-256 patch_hash."
        )

    if patch_content is None or not isinstance(patch_content, str):
        raise ArtifactMismatchError(
            "Missing required patch content: cannot release without verifying "
            "exact approved patch bytes."
        )

    if not patch_content or not patch_content.strip():
        raise ArtifactMismatchError(
            "Patch content is empty: cannot verify or release an empty patch."
        )

    computed_hash = compute_patch_sha256(patch_content)
    if not hmac.compare_digest(computed_hash, cleaned_expected):
        raise ArtifactMismatchError(
            f"Patch content SHA-256 mismatch: computed '{computed_hash}' "
            f"does not match approved binding '{cleaned_expected}'."
        )

    return computed_hash
