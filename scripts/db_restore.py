"""CLI utility to verify and atomically restore a SQLite backup."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.app.core.db_maintenance import restore_sqlite_database


def main() -> int:
    """Restore a checksummed SQLite backup after integrity verification."""
    parser = argparse.ArgumentParser(
        description="Restore verified AgentForge SQLite backup."
    )
    parser.add_argument(
        "--backup", type=Path, required=True, help="Backup SQLite DB path"
    )
    parser.add_argument(
        "--target", type=Path, required=True, help="Target SQLite DB path"
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional explicit SHA-256 manifest JSON path",
    )
    parser.add_argument(
        "--no-pre-restore-backup",
        action="store_true",
        help="Skip creating pre-restore safety snapshot of target DB",
    )
    parser.add_argument(
        "--allow-unverified-legacy",
        action="store_true",
        help="Explicit opt-in to restore legacy backups lacking .sha256.json manifest",
    )
    args = parser.parse_args()
    result = restore_sqlite_database(
        args.backup,
        args.target,
        manifest_path=args.manifest,
        create_pre_restore_backup=not args.no_pre_restore_backup,
        require_manifest=not args.allow_unverified_legacy,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
