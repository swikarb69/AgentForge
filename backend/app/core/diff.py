"""Strict unified diff parser and deterministic patch reconstruction.

Supports standard ``git diff`` output (including quoted paths, extended
headers, renames, additions, modifications, and deletions) as well as plain
unified diffs emitted by ``PatchBuilder``. Rejects malformed headers, truncated
hunks, binary sections, ambiguous path specifications, and unsafe paths.
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Sequence
from dataclasses import dataclass

from backend.app.core.paths import PathValidationError, validate_repo_relative_path
from backend.app.planning.models import ChangeType

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_DIFF_GIT_PREFIX = "diff --git "
_NO_NEWLINE_MARKER = "\\ No newline at end of file"


class DiffParseError(ValueError):
    """Raised when a unified diff is malformed, binary, ambiguous, or unsafe."""


@dataclass(frozen=True)
class DiffHunk:
    """Validated hunk from a unified diff."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    lines: tuple[str, ...]
    old_trailing_newline: bool = True
    new_trailing_newline: bool = True


@dataclass(frozen=True)
class DiffFileChange:
    """Validated single-file change parsed from a unified diff."""

    path: str
    old_path: str | None
    new_path: str | None
    change_type: ChangeType
    hunks: tuple[DiffHunk, ...]
    is_rename: bool = False
    is_binary: bool = False

    @property
    def affected_paths(self) -> tuple[str, ...]:
        """Return all repository-relative paths touched by this file change."""
        paths: list[str] = []
        if self.old_path is not None:
            paths.append(self.old_path)
        if self.new_path is not None and self.new_path not in paths:
            paths.append(self.new_path)
        return tuple(paths)


@dataclass(frozen=True)
class ParsedUnifiedDiff:
    """Complete parsed representation of a unified diff."""

    files: tuple[DiffFileChange, ...]
    paths: tuple[str, ...]


def _unquote_c_escaped_path(token: str) -> str:
    """Decode a C-quoted git path token like '\"a/foo\\040bar.py\"'."""
    if len(token) < 2 or token[0] != '"' or token[-1] != '"':
        raise DiffParseError(f"Malformed quoted diff path: {token!r}")
    inner = token[1:-1]
    try:
        # Git uses C escape sequences encoded cleanly via unicode_escape
        decoded = codecs.decode(inner.encode("utf-8"), "unicode_escape")
    except Exception as exc:
        raise DiffParseError(
            f"Invalid escape sequence in diff path: {token!r}"
        ) from exc
    return decoded


def _split_diff_git_tokens(line: str) -> tuple[str, str]:
    """Split ``diff --git <old> <new>`` handling optional C-quoted paths."""
    rest = line[len(_DIFF_GIT_PREFIX) :]
    if not rest:
        raise DiffParseError("Empty 'diff --git' header.")

    tokens: list[str] = []
    idx = 0
    n = len(rest)
    while idx < n:
        while idx < n and rest[idx] == " ":
            idx += 1
        if idx >= n:
            break
        if rest[idx] == '"':
            end = idx + 1
            escaped = False
            while end < n:
                ch = rest[end]
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    break
                end += 1
            if end >= n or rest[end] != '"':
                raise DiffParseError(f"Unterminated quoted path in '{line}'.")
            tokens.append(_unquote_c_escaped_path(rest[idx : end + 1]))
            idx = end + 1
        else:
            # Handle standard unquoted a/<path> b/<path> (including spaces if
            # unambiguous when two tokens start cleanly with a/ and b/)
            if not tokens and rest.startswith("a/") and " b/" in rest:
                split_pos = rest.find(" b/")
                # Only use heuristic split when remaining chunk has a single b/
                candidate_b = rest[split_pos + 1 :]
                if rest.count(" b/") == 1 and not candidate_b.endswith(" "):
                    tokens.append(rest[idx:split_pos])
                    tokens.append(candidate_b)
                    break
            end = rest.find(" ", idx)
            if end == -1:
                tokens.append(rest[idx:])
                idx = n
            else:
                tokens.append(rest[idx:end])
                idx = end + 1

    if len(tokens) != 2:
        raise DiffParseError(
            f"Malformed 'diff --git' header (expected 2 paths, got {len(tokens)}): "
            f"{line!r}"
        )
    return tokens[0], tokens[1]


def _parse_header_path(raw_spec: str) -> str:
    """Extract path from a header value after ``--- `` / ``+++ `` / rename."""
    # Strip optional unified-diff timestamp suffix after tab
    head = raw_spec.split("\t", 1)[0]
    if head.startswith('"') and head.endswith('"'):
        head = _unquote_c_escaped_path(head)
    if not head:
        raise DiffParseError("Empty path in diff header.")
    return head


def _strip_diff_prefix(path: str, expected_prefixes: tuple[str, ...]) -> str:
    """Strip single git ``a/`` or ``b/`` prefix when present."""
    for prefix in expected_prefixes:
        if path.startswith(prefix):
            return path[len(prefix) :]
    return path


def _validate_diff_path(
    raw_path: str,
    *,
    expected_prefixes: tuple[str, ...],
    protected_paths: Sequence[str] | None,
) -> str:
    """Strip standard diff prefix then enforce canonical path validation."""
    cleaned = _strip_diff_prefix(raw_path, expected_prefixes)
    try:
        return validate_repo_relative_path(cleaned, protected_paths=protected_paths)
    except PathValidationError as exc:
        raise DiffParseError(str(exc)) from exc


def _parse_hunks(
    lines: list[str],
    start_idx: int,
    *,
    file_label: str,
) -> tuple[tuple[DiffHunk, ...], int]:
    """Parse consecutive @@ hunks starting at *start_idx*."""
    hunks: list[DiffHunk] = []
    idx = start_idx
    n = len(lines)

    while idx < n:
        line = lines[idx]
        if not line.strip():
            break
        if line.startswith(_DIFF_GIT_PREFIX) or line.startswith("--- "):
            break

        match = _HUNK_HEADER_RE.match(line)
        if not match:
            raise DiffParseError(
                f"Malformed line in diff for '{file_label}' (expected hunk header): "
                f"{line!r}"
            )

        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1

        idx += 1
        old_seen = 0
        new_seen = 0
        hunk_lines: list[str] = []
        old_trailing_newline = True
        new_trailing_newline = True
        last_body_prefix: str | None = None

        while idx < n and (old_seen < old_count or new_seen < new_count):
            body_line = lines[idx]
            if body_line == _NO_NEWLINE_MARKER:
                if last_body_prefix == "-":
                    old_trailing_newline = False
                elif last_body_prefix == "+":
                    new_trailing_newline = False
                else:
                    old_trailing_newline = False
                    new_trailing_newline = False
                idx += 1
                continue

            if not body_line:
                raise DiffParseError(
                    f"Truncated or invalid empty line in hunk for '{file_label}'."
                )

            prefix = body_line[0]
            if prefix == " ":
                old_seen += 1
                new_seen += 1
            elif prefix == "-":
                old_seen += 1
            elif prefix == "+":
                new_seen += 1
            else:
                raise DiffParseError(
                    f"Invalid hunk line prefix {prefix!r} in diff for '{file_label}'."
                )

            if old_seen > old_count or new_seen > new_count:
                raise DiffParseError(
                    f"Hunk line count overflow in diff for '{file_label}' "
                    f"(expected -{old_count} +{new_count}, "
                    f"got -{old_seen} +{new_seen})."
                )

            hunk_lines.append(body_line)
            last_body_prefix = prefix
            idx += 1

        # Handle trailing "\ No newline at end of file" right after hunk lines
        if idx < n and lines[idx] == _NO_NEWLINE_MARKER:
            if last_body_prefix == "-":
                old_trailing_newline = False
            elif last_body_prefix == "+":
                new_trailing_newline = False
            else:
                old_trailing_newline = False
                new_trailing_newline = False
            idx += 1

        if old_seen != old_count or new_seen != new_count:
            raise DiffParseError(
                f"Incomplete hunk in diff for '{file_label}': expected "
                f"-{old_count} +{new_count}, saw -{old_seen} +{new_seen}."
            )

        hunks.append(
            DiffHunk(
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                header=line,
                lines=tuple(hunk_lines),
                old_trailing_newline=old_trailing_newline,
                new_trailing_newline=new_trailing_newline,
            )
        )

    return tuple(hunks), idx


def parse_unified_diff(
    patch_content: str,
    *,
    allow_deletes: bool = True,
    allow_binary: bool = False,
    protected_paths: Sequence[str] | None = None,
) -> ParsedUnifiedDiff:
    """Parse and strictly validate a unified diff string.

    Validates every file path with :func:`validate_repo_relative_path`, verifies
    header consistency, rejects binary patches (by default) and deletions (when
    *allow_deletes* is False), and verifies all hunk counts match exactly.
    """
    if not isinstance(patch_content, str) or not patch_content.strip():
        raise DiffParseError("Patch content is empty.")
    if "\x00" in patch_content:
        raise DiffParseError("Patch content contains forbidden NUL bytes.")

    raw_lines = patch_content.splitlines()
    # Ignore empty trailing line caused by trailing newline when splitting lines
    n = len(raw_lines)
    idx = 0

    # Allow leading comment lines generated by PatchBuilder before the first diff
    while idx < n and (not raw_lines[idx].strip() or raw_lines[idx].startswith("#")):
        if raw_lines[idx].startswith("--- ") or raw_lines[idx].startswith(
            _DIFF_GIT_PREFIX
        ):
            break
        idx += 1

    if idx >= n:
        raise DiffParseError("Patch contains no file diff headers.")

    parsed_files: list[DiffFileChange] = []
    seen_targets: set[str] = set()

    while idx < n:
        line = raw_lines[idx]
        if not line.strip():
            idx += 1
            continue

        git_old_norm: str | None = None
        git_new_norm: str | None = None
        rename_from_norm: str | None = None
        rename_to_norm: str | None = None
        new_file_mode = False
        deleted_file_mode = False
        has_git_header = False

        if line.startswith(_DIFF_GIT_PREFIX):
            has_git_header = True
            git_a, git_b = _split_diff_git_tokens(line)
            if not git_a.startswith("a/") or not git_b.startswith("b/"):
                raise DiffParseError(
                    f"'diff --git' paths must use 'a/' and 'b/' prefixes: {line!r}"
                )
            git_old_norm = _validate_diff_path(
                git_a, expected_prefixes=("a/",), protected_paths=protected_paths
            )
            git_new_norm = _validate_diff_path(
                git_b, expected_prefixes=("b/",), protected_paths=protected_paths
            )
            idx += 1

            # Consume extended git diff headers
            while idx < n:
                ext = raw_lines[idx]
                if ext.startswith("new file mode "):
                    new_file_mode = True
                elif ext.startswith("deleted file mode "):
                    deleted_file_mode = True
                elif ext.startswith("rename from "):
                    rename_from_norm = _validate_diff_path(
                        _parse_header_path(ext[len("rename from ") :]),
                        expected_prefixes=(),
                        protected_paths=protected_paths,
                    )
                elif ext.startswith("rename to "):
                    rename_to_norm = _validate_diff_path(
                        _parse_header_path(ext[len("rename to ") :]),
                        expected_prefixes=(),
                        protected_paths=protected_paths,
                    )
                elif ext.startswith(
                    (
                        "old mode ",
                        "new mode ",
                        "index ",
                        "similarity index ",
                        "dissimilarity index ",
                        "copy from ",
                        "copy to ",
                    )
                ):
                    pass
                elif ext.startswith("GIT binary patch") or (
                    ext.startswith("Binary files ") and ext.endswith(" differ")
                ):
                    if not allow_binary:
                        raise DiffParseError("Binary patches are prohibited.")
                    if rename_from_norm and rename_to_norm:
                        target_bin = rename_to_norm
                        change_bin = ChangeType.MODIFY
                    elif deleted_file_mode:
                        target_bin = git_old_norm
                        change_bin = ChangeType.DELETE
                    else:
                        target_bin = git_new_norm
                        change_bin = (
                            ChangeType.CREATE if new_file_mode else ChangeType.MODIFY
                        )
                    parsed_files.append(
                        DiffFileChange(
                            path=target_bin,
                            old_path=None if new_file_mode else git_old_norm,
                            new_path=None if deleted_file_mode else git_new_norm,
                            change_type=change_bin,
                            hunks=(),
                            is_rename=bool(rename_from_norm and rename_to_norm),
                            is_binary=True,
                        )
                    )
                    idx += 1
                    break
                elif ext.startswith("--- ") or ext.startswith(_DIFF_GIT_PREFIX):
                    break
                else:
                    raise DiffParseError(
                        f"Unexpected git diff extended header line: {ext!r}"
                    )
                idx += 1
            else:
                # Reached EOF after extended headers (e.g., pure rename without hunks)
                pass

            if (
                parsed_files
                and parsed_files[-1].is_binary
                and (
                    idx >= n
                    or raw_lines[idx - 1].startswith("Binary files ")
                    or raw_lines[idx - 1].startswith("GIT binary patch")
                )
            ):
                continue

            # Pure rename with zero content changes (no --- / +++ headers)
            if (
                (idx >= n or raw_lines[idx].startswith(_DIFF_GIT_PREFIX))
                and rename_from_norm
                and rename_to_norm
            ):
                if rename_from_norm != git_old_norm or rename_to_norm != git_new_norm:
                    raise DiffParseError(
                        "Ambiguous rename paths between 'diff --git' and "
                        "'rename' headers."
                    )
                if rename_to_norm in seen_targets:
                    raise DiffParseError(
                        f"Duplicate file section in diff for '{rename_to_norm}'."
                    )
                seen_targets.add(rename_to_norm)
                parsed_files.append(
                    DiffFileChange(
                        path=rename_to_norm,
                        old_path=rename_from_norm,
                        new_path=rename_to_norm,
                        change_type=ChangeType.MODIFY,
                        hunks=(),
                        is_rename=True,
                    )
                )
                continue

        if idx >= n or not raw_lines[idx].startswith("--- "):
            raise DiffParseError(
                f"Expected '--- ' diff header at line {idx + 1}, got: "
                f"{raw_lines[idx]!r}"
                if idx < n
                else "Unexpected end of diff before '--- ' header."
            )

        minus_raw = _parse_header_path(raw_lines[idx][4:])
        idx += 1
        if idx >= n or not raw_lines[idx].startswith("+++ "):
            raise DiffParseError(
                f"Expected '+++ ' diff header immediately after '--- {minus_raw}'."
            )
        plus_raw = _parse_header_path(raw_lines[idx][4:])
        idx += 1

        if minus_raw == "/dev/null" and plus_raw == "/dev/null":
            raise DiffParseError("Both '---' and '+++' cannot be /dev/null.")

        old_norm: str | None = (
            None
            if minus_raw == "/dev/null"
            else _validate_diff_path(
                minus_raw, expected_prefixes=("a/",), protected_paths=protected_paths
            )
        )
        new_norm: str | None = (
            None
            if plus_raw == "/dev/null"
            else _validate_diff_path(
                plus_raw, expected_prefixes=("b/",), protected_paths=protected_paths
            )
        )

        # Cross-verify git headers when present
        if has_git_header:
            if new_file_mode and old_norm is not None:
                raise DiffParseError("new file mode requires '--- /dev/null'.")
            if deleted_file_mode and new_norm is not None:
                raise DiffParseError("deleted file mode requires '+++ /dev/null'.")
            if old_norm is not None and old_norm != git_old_norm:
                raise DiffParseError(
                    f"Ambiguous old path in diff headers: "
                    f"'{git_old_norm}' vs '{old_norm}'"
                )
            if new_norm is not None and new_norm != git_new_norm:
                raise DiffParseError(
                    f"Ambiguous new path in diff headers: "
                    f"'{git_new_norm}' vs '{new_norm}'"
                )
            if rename_from_norm is not None and old_norm not in {
                None,
                rename_from_norm,
            }:
                raise DiffParseError("Mismatch between 'rename from' and '---' path.")
            if rename_to_norm is not None and new_norm not in {None, rename_to_norm}:
                raise DiffParseError("Mismatch between 'rename to' and '+++' path.")

        is_rename = bool(
            (rename_from_norm and rename_to_norm)
            or (old_norm is not None and new_norm is not None and old_norm != new_norm)
        )

        if old_norm is None:
            if new_norm is None:
                raise DiffParseError("Unified diff target path is missing.")
            change_type = ChangeType.CREATE
            primary_path = new_norm
        elif new_norm is None:
            change_type = ChangeType.DELETE
            primary_path = old_norm
        else:
            change_type = ChangeType.MODIFY
            primary_path = new_norm

        if change_type == ChangeType.DELETE and not allow_deletes:
            raise DiffParseError(
                f"File deletion is prohibited in diff: '{primary_path}'"
            )

        hunks, idx = _parse_hunks(raw_lines, idx, file_label=primary_path)
        if not hunks and not (
            is_rename or (has_git_header and (new_file_mode or deleted_file_mode))
        ):
            raise DiffParseError(
                f"Diff section for '{primary_path}' contains no valid hunks."
            )

        if primary_path in seen_targets:
            raise DiffParseError(
                f"Duplicate file section in diff for '{primary_path}'."
            )
        seen_targets.add(primary_path)

        parsed_files.append(
            DiffFileChange(
                path=primary_path,
                old_path=old_norm,
                new_path=new_norm,
                change_type=change_type,
                hunks=hunks,
                is_rename=is_rename,
            )
        )

    if not parsed_files:
        raise DiffParseError("Unified diff contained zero file changes.")

    all_paths: list[str] = []
    for item in parsed_files:
        for touched in item.affected_paths:
            if touched not in all_paths:
                all_paths.append(touched)

    return ParsedUnifiedDiff(files=tuple(parsed_files), paths=tuple(all_paths))


def apply_file_hunks(
    base_content: str | None, file_change: DiffFileChange
) -> str | None:
    """Apply parsed unified-diff hunks deterministically to *base_content*.

    Returns the reconstructed target file text, or ``None`` when the file
    change is a deletion. Raises ``DiffParseError`` if hunks fail to match.
    """
    if file_change.is_binary:
        raise DiffParseError(
            f"Cannot apply binary diff for '{file_change.path}' in text mode."
        )
    if file_change.change_type == ChangeType.DELETE:
        if base_content is None:
            raise DiffParseError(
                f"Cannot delete missing base file '{file_change.path}'."
            )
        return None

    if file_change.change_type == ChangeType.CREATE:
        if base_content not in {None, ""}:
            raise DiffParseError(
                f"Cannot create file '{file_change.path}' because base content exists."
            )
        base_lines: list[str] = []
    else:
        if base_content is None:
            raise DiffParseError(
                f"Missing base file content for modifying '{file_change.path}'."
            )
        base_lines = base_content.splitlines()

    if not file_change.hunks:
        if file_change.is_rename:
            return base_content or ""
        if file_change.change_type == ChangeType.CREATE:
            return ""
        raise DiffParseError(f"No hunks available for '{file_change.path}'.")

    result_lines: list[str] = []
    cursor = 0
    if file_change.change_type == ChangeType.CREATE:
        trailing_newline = True
    else:
        trailing_newline = bool(base_content and base_content.endswith(("\n", "\r\n")))

    for hunk in file_change.hunks:
        target_idx = 0 if hunk.old_start == 0 else hunk.old_start - 1
        if target_idx < cursor or target_idx > len(base_lines):
            raise DiffParseError(
                f"Hunk offset out of bounds for '{file_change.path}' at line "
                f"{hunk.old_start}."
            )
        result_lines.extend(base_lines[cursor:target_idx])
        cursor = target_idx

        for body_line in hunk.lines:
            op = body_line[0]
            text = body_line[1:]
            if op == " ":
                if cursor >= len(base_lines) or base_lines[cursor] != text:
                    raise DiffParseError(
                        f"Hunk context mismatch in '{file_change.path}' near line "
                        f"{cursor + 1}."
                    )
                result_lines.append(text)
                cursor += 1
            elif op == "-":
                if cursor >= len(base_lines) or base_lines[cursor] != text:
                    raise DiffParseError(
                        f"Hunk removal mismatch in '{file_change.path}' near line "
                        f"{cursor + 1}."
                    )
                cursor += 1
            elif op == "+":
                result_lines.append(text)
        reaches_eof = (
            hunk.old_start == 0
            or (target_idx + hunk.old_count) >= len(base_lines)
            or not hunk.old_trailing_newline
            or not hunk.new_trailing_newline
        )
        if reaches_eof:
            trailing_newline = hunk.new_trailing_newline

    result_lines.extend(base_lines[cursor:])
    if not result_lines:
        return ""
    output = "\n".join(result_lines)
    if trailing_newline:
        output += "\n"
    return output
