"""CLI utility to create an encrypted coordinated AgentForge DR backup."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.app.core.dr_backup import create_encrypted_backup_bundle  # noqa: E402


def main() -> int:
    """Create a coordinated encrypted AgentForge DR backup bundle."""
    parser = argparse.ArgumentParser(
        description="Create coordinated AES-256-GCM encrypted AgentForge DR backup."
    )
    parser.add_argument(
        "--source-db", type=Path, required=True, help="Source SQLite DB path"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="Destination .afbak bundle path"
    )
    parser.add_argument(
        "--artifacts-dir", type=Path, default=None, help="ARTIFACT_DIR path"
    )
    parser.add_argument(
        "--workspaces-dir", type=Path, default=None, help="Optional workspace dir"
    )
    parser.add_argument(
        "--keycloak-dump", type=Path, default=None, help="Optional Keycloak pg_dump"
    )
    parser.add_argument(
        "--config-path",
        type=Path,
        action="append",
        default=[],
        help="Optional non-secret deployment config file/dir (repeatable)",
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        required=True,
        help="File containing backup encryption passphrase (>=16 chars)",
    )
    args = parser.parse_args()
    summary = create_encrypted_backup_bundle(
        source_db=args.source_db,
        output_bundle=args.output,
        artifacts_dir=args.artifacts_dir,
        workspaces_dir=args.workspaces_dir,
        keycloak_dump_file=args.keycloak_dump,
        config_paths=args.config_path or None,
        key_file=args.key_file,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
