"""Zero-cost additive automated backup CLI entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.app.core.backup_automation import (  # noqa: E402
    DEFAULT_BACKUP_DIR,
    DEFAULT_MIN_FREE_BYTES,
    EXIT_VALIDATION_ERROR,
    BackupAutomationError,
    run_automated_backup,
)


def main() -> int:
    """Run additive encrypted backup with preflight, lock, and post-verify."""
    parser = argparse.ArgumentParser(
        description=(
            "Create additive AES-256-GCM AgentForge backup without overwriting "
            "or deleting existing backups."
        )
    )
    parser.add_argument(
        "--source-db", type=Path, required=True, help="Source SQLite DB path"
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_DIR,
        help="Destination backup directory (default: F:\\AgentForgeBackups)",
    )
    parser.add_argument(
        "--artifacts-dir", type=Path, default=None, help="ARTIFACT_DIR path"
    )
    parser.add_argument(
        "--workspaces-dir", type=Path, default=None, help="Optional workspaces dir"
    )
    parser.add_argument(
        "--keycloak-dump", type=Path, default=None, help="Optional Keycloak pg_dump"
    )
    parser.add_argument(
        "--config-path",
        type=Path,
        action="append",
        default=[],
        help="Optional non-secret deployment config path (repeatable)",
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        default=None,
        help="Regular file containing encryption passphrase (never pass value in CLI)",
    )
    parser.add_argument(
        "--output-bundle",
        type=Path,
        default=None,
        help="Optional explicit bundle path (must not already exist)",
    )
    parser.add_argument(
        "--min-free-bytes",
        type=int,
        default=DEFAULT_MIN_FREE_BYTES,
        help="Minimum destination free disk bytes required before starting",
    )
    args = parser.parse_args()

    try:
        result = run_automated_backup(
            source_db=args.source_db,
            backup_dir=args.backup_dir,
            artifacts_dir=args.artifacts_dir,
            workspaces_dir=args.workspaces_dir,
            keycloak_dump_file=args.keycloak_dump,
            config_paths=args.config_path or None,
            key_file=args.key_file,
            output_bundle=args.output_bundle,
            min_free_bytes=args.min_free_bytes,
        )
        print(json.dumps(result, indent=2))
        return 0
    except BackupAutomationError as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, indent=2),
            file=sys.stderr,
        )
        return exc.exit_code
    except Exception as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, indent=2),
            file=sys.stderr,
        )
        return EXIT_VALIDATION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
