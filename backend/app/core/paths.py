"""Canonical repository-relative path validation and protected-path matching.

Shared security boundary used by context building, patch validation,
readiness checks, patch application, and release providers so that path
traversal, encoding bypasses, and protected-path rules are enforced
consistently from one single source of truth.
"""

from __future__ import annotations

import fnmatch
import posixpath
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath

from backend.app.core.config import settings


class PathValidationError(ValueError):
    """Raised when a path fails canonical repository-relative safety checks."""


_ENCODED_BYPASS_TOKENS = ("%2e", "%2f", "%5c", "%00")


def is_protected_path(
    path: str | Path,
    protected_paths: Sequence[str] | None = None,
) -> bool:
    """Return True if *path* matches any configured protected path pattern.

    Matching is case-insensitive and applies across full paths, path prefixes,
    subpath suffixes, and individual filename components.
    """
    raw = str(path).strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    lower_path = raw.lstrip("/").lower()
    if not lower_path:
        return False

    parts = [part for part in lower_path.split("/") if part]
    if not parts:
        return False
    file_name = parts[-1]

    patterns = (
        protected_paths if protected_paths is not None else settings.PROTECTED_PATHS
    )
    for pattern in patterns:
        prot_clean = str(pattern).strip().replace("\\", "/").lstrip("/").lower()
        if not prot_clean:
            continue

        if "/" in prot_clean:
            if fnmatch.fnmatch(lower_path, prot_clean):
                return True
            if any(
                fnmatch.fnmatch("/".join(parts[i:]), prot_clean)
                for i in range(len(parts))
            ):
                return True
        else:
            if fnmatch.fnmatch(file_name, prot_clean):
                return True
            if any(fnmatch.fnmatch(part, prot_clean) for part in parts):
                return True
            if fnmatch.fnmatch(lower_path, prot_clean):
                return True

    return False


def validate_repo_relative_path(
    raw_path: str | Path,
    *,
    repo_root: Path | None = None,
    protected_paths: Sequence[str] | None = None,
    reject_backslashes: bool = True,
) -> str:
    """Validate and canonicalize a safe repository-relative POSIX path.

    Raises ``PathValidationError`` for empty paths, whitespace padding,
    NUL/control characters, URL-encoded traversal sequences, UNC or absolute
    paths, Windows drive-qualified or ADS paths, traversal segments,
    non-canonical segments (``.``, ``//``, trailing ``/``), alternate
    backslash separators, protected paths, or symlinks/paths escaping
    *repo_root*.
    """
    raw = str(raw_path)
    stripped = raw.strip()
    if not stripped:
        raise PathValidationError("Repository file path cannot be empty.")
    if raw != stripped:
        raise PathValidationError(
            f"Leading or trailing whitespace is prohibited in path: {raw_path!r}"
        )
    if "\x00" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PathValidationError(
            "Control characters and NUL bytes are prohibited in path."
        )

    lowered = raw.lower()
    if any(token in lowered for token in _ENCODED_BYPASS_TOKENS):
        raise PathValidationError(
            f"URL-encoded traversal or separator sequence is prohibited: '{raw}'"
        )

    # UNC paths, network shares, and absolute POSIX/Windows root prefixes
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise PathValidationError(f"UNC or network path is prohibited: '{raw}'")
    if raw.startswith("/") or raw.startswith("\\"):
        raise PathValidationError(
            f"Absolute path is prohibited; expected relative path: '{raw}'"
        )

    # Windows drive letters (C:foo, C:/foo) and NTFS alternate data streams
    win_path = PureWindowsPath(raw)
    if ":" in raw or bool(win_path.drive) or win_path.is_absolute():
        raise PathValidationError(
            f"Drive-qualified or stream-qualified path is prohibited: '{raw}'"
        )

    # Check protected path rules before backslash rejection so protected files
    # supplied with Windows separators report an explicit protected-path error.
    slash_norm = raw.replace("\\", "/")
    if is_protected_path(slash_norm, protected_paths=protected_paths):
        raise PathValidationError(
            f"Access to protected path is prohibited: '{slash_norm}'"
        )

    if reject_backslashes and "\\" in raw:
        raise PathValidationError(
            f"Alternate backslash separator is prohibited; use POSIX '/': '{raw}'"
        )

    parts = slash_norm.split("/")
    if any(part == "" for part in parts):
        raise PathValidationError(
            f"Empty or trailing path segment is prohibited (non-canonical): '{raw}'"
        )
    if "." in parts:
        raise PathValidationError(
            f"Current-directory segment '.' is prohibited (non-canonical): '{raw}'"
        )
    if ".." in parts:
        raise PathValidationError(f"Path traversal ('..') is prohibited: '{raw}'")

    canonical = posixpath.normpath(slash_norm)
    if canonical != slash_norm or canonical in {".", ".."} or canonical.startswith("/"):
        raise PathValidationError(f"Non-canonical path is prohibited: '{raw}'")

    if repo_root is not None:
        resolved_root = repo_root.resolve()
        current = resolved_root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise PathValidationError(
                    f"Symlink path component is prohibited: '{canonical}'"
                )
        resolved_target = current.resolve()
        if not resolved_target.is_relative_to(resolved_root):
            raise PathValidationError(
                f"Path escapes repository boundary: '{canonical}'"
            )

    return canonical
