"""CLI utility to verify and restore an encrypted AgentForge DR backup."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.app.core.dr_backup import (  # noqa: E402
    restore_encrypted_backup_bundle,
    verify_encrypted_backup_bundle,
)


def main() -> int:
    """Verify or restore a coordinated encrypted AgentForge DR bundle."""
    parser = argparse.ArgumentParser(
        description="Verify or restore an encrypted AgentForge DR backup bundle."
    )
    parser.add_argument(
        "--bundle", type=Path, required=True, help="Encrypted .afbak bundle path"
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        required=True,
        help="File containing backup encryption passphrase",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Decrypt and verify checksums without modifying target paths",
    )
    parser.add_argument(
        "--target-db", type=Path, default=None, help="Target SQLite DB path"
    )
    parser.add_argument(
        "--target-artifacts-dir",
        type=Path,
        default=None,
        help="Target ARTIFACT_DIR path",
    )
    parser.add_argument(
        "--target-workspaces-dir",
        type=Path,
        default=None,
        help="Target workspace directory path",
    )
    parser.add_argument(
        "--target-keycloak-dump",
        type=Path,
        default=None,
        help="Destination path for restored Keycloak pg_dump",
    )
    parser.add_argument(
        "--target-config-dir",
        type=Path,
        default=None,
        help="Destination directory for restored non-secret config files",
    )
    parser.add_argument(
        "--clean-target-dirs",
        action="store_true",
        help="Clear existing artifact/workspace/config directories before restore",
    )
    args = parser.parse_args()
    if args.verify_only:
        summary = verify_encrypted_backup_bundle(
            args.bundle,
            key_file=args.key_file,
        )
    else:
        if args.target_db is None:
            parser.error("--target-db is required unless --verify-only is set")
        summary = restore_encrypted_backup_bundle(
            bundle_path=args.bundle,
            target_db=args.target_db,
            target_artifacts_dir=args.target_artifacts_dir,
            target_workspaces_dir=args.target_workspaces_dir,
            target_keycloak_dump=args.target_keycloak_dump,
            target_config_dir=args.target_config_dir,
            key_file=args.key_file,
            clean_target_dirs=args.clean_target_dirs,
        )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
