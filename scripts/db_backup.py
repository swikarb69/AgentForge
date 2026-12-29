"""CLI utility to create and verify an online SQLite backup."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.app.core.db_maintenance import backup_sqlite_database


def main() -> int:
    """Create a checksummed SQLite backup."""
    parser = argparse.ArgumentParser(
        description="Create verified AgentForge SQLite backup."
    )
    parser.add_argument(
        "--source", type=Path, required=True, help="Source SQLite DB path"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="Destination backup path"
    )
    args = parser.parse_args()
    manifest = backup_sqlite_database(args.source, args.output)
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
