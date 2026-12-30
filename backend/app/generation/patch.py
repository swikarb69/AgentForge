"""Unified diff patch generator and artifact management."""

import difflib
from datetime import UTC, datetime
from pathlib import Path

from backend.app.core.config import settings
from backend.app.generation.models import GeneratedFileChange, SourceContext
from backend.app.planning.models import ChangeType

_NO_NEWLINE_MARKER = "\\ No newline at end of file"


def _split_lines_preserve_eol(content: str) -> tuple[list[str], bool]:
    """Split text on CRLF or LF while preserving trailing-newline state."""
    if not content:
        return [], False
    normalized = content.replace("\r\n", "\n")
    has_trailing_nl = normalized.endswith("\n")
    if has_trailing_nl:
        normalized = normalized[:-1]
    return normalized.split("\n"), has_trailing_nl


def _format_range_unified(start: int, stop: int) -> str:
    """Format a 0-based [start, stop) slice in standard unified-diff notation."""
    beginning = start + 1
    length = stop - start
    if length == 1:
        return f"{beginning}"
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


def _build_hunk_groups(
    old_lines: list[str],
    new_lines: list[str],
    *,
    old_nl: bool,
    new_nl: bool,
    context_lines: int = 3,
) -> list[list[tuple[str, int, int, int, int]]]:
    """Build grouped SequenceMatcher opcodes including EOF trailing-newline edits."""
    groups: list[list[tuple[str, int, int, int, int]]] = [
        list(group)
        for group in difflib.SequenceMatcher(
            None, old_lines, new_lines
        ).get_grouped_opcodes(n=context_lines)
    ]

    if old_nl == new_nl or not old_lines or not new_lines:
        return groups

    last_old = len(old_lines) - 1
    last_new = len(new_lines) - 1

    if not groups:
        ctx_start = max(0, last_old - context_lines)
        ctx_new_start = max(0, last_new - context_lines)
        synthetic: list[tuple[str, int, int, int, int]] = []
        if ctx_start < last_old:
            synthetic.append(("equal", ctx_start, last_old, ctx_new_start, last_new))
        synthetic.append(
            ("replace", last_old, len(old_lines), last_new, len(new_lines))
        )
        return [synthetic]

    last_group = groups[-1]
    tag, i1, i2, j1, j2 = last_group[-1]
    if i2 == len(old_lines) and j2 == len(new_lines):
        if tag == "equal":
            last_group.pop()
            if i1 < last_old or j1 < last_new:
                last_group.append(("equal", i1, last_old, j1, last_new))
            last_group.append(
                ("replace", last_old, len(old_lines), last_new, len(new_lines))
            )
    else:
        eof_ctx_old = max(0, last_old - context_lines)
        eof_ctx_new = max(0, last_new - context_lines)
        if eof_ctx_old <= i2 and eof_ctx_new <= j2:
            if i2 < last_old or j2 < last_new:
                last_group.append(("equal", i2, last_old, j2, last_new))
            last_group.append(
                ("replace", last_old, len(old_lines), last_new, len(new_lines))
            )
        else:
            extra: list[tuple[str, int, int, int, int]] = []
            if eof_ctx_old < last_old:
                extra.append(("equal", eof_ctx_old, last_old, eof_ctx_new, last_new))
            extra.append(
                ("replace", last_old, len(old_lines), last_new, len(new_lines))
            )
            groups.append(extra)

    return groups


class PatchBuilder:
    """Builds unified diffs from proposed file changes and persists patch artifacts."""

    def __init__(
        self,
        artifact_dir: str | Path | None = None,
    ) -> None:
        """Initialize patch builder with configured artifact directory."""
        resolved_dir = (
            artifact_dir
            if artifact_dir is not None
            else settings.GENERATION_ARTIFACT_DIR
        )
        self.artifact_dir = Path(resolved_dir)

    def build_diff(
        self,
        change: GeneratedFileChange,
        context: SourceContext,
    ) -> str:
        """Create unified diff for a single file change with exact EOF newlines."""
        norm_path = change.path.strip().replace("\\", "/").lstrip("/")
        file_ctx = context.target_files.get(norm_path)
        original_content = file_ctx.original_content if file_ctx is not None else ""

        is_delete = change.change_type == ChangeType.DELETE
        is_create = change.change_type == ChangeType.CREATE and (
            file_ctx is None or (not file_ctx.exists and not file_ctx.original_content)
        )
        new_content = "" if is_delete else (change.content or "")

        if not is_create and not is_delete and original_content == new_content:
            return ""

        if is_create and new_content == "":
            return (
                f"diff --git a/{norm_path} b/{norm_path}\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                f"+++ b/{norm_path}\n"
            )
        if is_delete and original_content == "":
            return (
                f"diff --git a/{norm_path} b/{norm_path}\n"
                "deleted file mode 100644\n"
                f"--- a/{norm_path}\n"
                "+++ /dev/null\n"
            )

        old_lines, old_nl = _split_lines_preserve_eol(original_content)
        new_lines, new_nl = _split_lines_preserve_eol(new_content)

        groups = _build_hunk_groups(
            old_lines,
            new_lines,
            old_nl=old_nl,
            new_nl=new_nl,
        )
        if not groups:
            return ""

        fromfile = "/dev/null" if is_create else f"a/{norm_path}"
        tofile = "/dev/null" if is_delete else f"b/{norm_path}"

        out_lines: list[str] = [f"--- {fromfile}", f"+++ {tofile}"]
        for group in groups:
            first = group[0]
            last = group[-1]
            old_range = _format_range_unified(first[1], last[2])
            new_range = _format_range_unified(first[3], last[4])
            out_lines.append(f"@@ -{old_range} +{new_range} @@")

            for tag, i1, i2, j1, j2 in group:
                if tag == "equal":
                    for i in range(i1, i2):
                        out_lines.append(f" {old_lines[i]}")
                    if (
                        i2 == len(old_lines)
                        and j2 == len(new_lines)
                        and old_lines
                        and new_lines
                        and not old_nl
                        and not new_nl
                    ):
                        out_lines.append(_NO_NEWLINE_MARKER)
                    continue

                if tag in ("replace", "delete"):
                    for i in range(i1, i2):
                        out_lines.append(f"-{old_lines[i]}")
                    if i2 == len(old_lines) and i2 > i1 and not old_nl:
                        out_lines.append(_NO_NEWLINE_MARKER)

                if tag in ("replace", "insert"):
                    for j in range(j1, j2):
                        out_lines.append(f"+{new_lines[j]}")
                    if j2 == len(new_lines) and j2 > j1 and not new_nl:
                        out_lines.append(_NO_NEWLINE_MARKER)

        return "\n".join(out_lines) + "\n"

    def build_patch(
        self,
        generation_id: str,
        plan_id: str,
        changes: list[GeneratedFileChange],
        context: SourceContext,
    ) -> str:
        """Create complete unified diff patch with auditable header."""
        header = [
            "# AgentForge Unified Diff Patch",
            f"# Generation ID: {generation_id}",
            f"# Plan ID: {plan_id}",
            f"# Repository: {context.repository_path}",
            f"# Timestamp: {datetime.now(UTC).isoformat()}",
            f"# Total Files: {len(changes)}",
            "",
        ]
        diff_blocks = []
        for change in changes:
            diff_text = self.build_diff(change, context)
            if diff_text:
                diff_blocks.append(diff_text)

        return "\n".join(header) + "\n" + "\n".join(diff_blocks)

    def save_artifact(
        self,
        generation_id: str,
        patch_content: str,
    ) -> Path:
        """Atomically save patch content to the reviewable artifact directory."""
        import os
        import tempfile

        clean_id = generation_id.strip()
        if (
            not clean_id
            or "\x00" in clean_id
            or "/" in clean_id
            or "\\" in clean_id
            or ":" in clean_id
            or ".." in Path(clean_id).parts
            or clean_id in (".", "..")
        ):
            raise ValueError(f"Unsafe generation artifact ID: {generation_id!r}")

        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        root_resolved = self.artifact_dir.resolve()
        artifact_path = (self.artifact_dir / f"{clean_id}.patch").resolve()
        if (
            not artifact_path.is_relative_to(root_resolved)
            or artifact_path.parent != root_resolved
            or artifact_path.is_symlink()
        ):
            raise ValueError(
                "Generation artifact path escapes root or uses symlink: "
                f"{artifact_path}"
            )
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{clean_id}.",
            suffix=".patch.tmp",
            dir=str(root_resolved),
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(patch_content.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            if os.name == "posix":
                os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, artifact_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return artifact_path
