"""Coordinated pre-cutover encrypted backup CLI for live AgentForge Docker volumes."""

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
)
from backend.app.core.docker_snapshot import run_live_docker_backup  # noqa: E402
from backend.app.core.logging_config import scrub_log_text  # noqa: E402


def main() -> int:
    """Snapshot live AgentForge Docker DB, volumes, and Keycloak PG into .afbak."""
    parser = argparse.ArgumentParser(
        description=(
            "Create an encrypted AES-256-GCM DR backup from running AgentForge "
            "Docker volumes and Keycloak PostgreSQL without modifying containers."
        )
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_DIR,
        help="Destination directory (default: F:\\AgentForgeBackups)",
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        default=None,
        help="Regular file containing passphrase (or AGENTFORGE_DR_KEY_FILE)",
    )
    parser.add_argument(
        "--app-container",
        default="agentforge-app",
        help="Running AgentForge backend container name",
    )
    parser.add_argument(
        "--postgres-container",
        default="agentforge-kc-postgres-iso",
        help="Running Keycloak PostgreSQL container name (empty to skip)",
    )
    parser.add_argument(
        "--min-free-bytes",
        type=int,
        default=DEFAULT_MIN_FREE_BYTES,
        help="Minimum destination free space required before staging",
    )
    args = parser.parse_args()

    pg_container = args.postgres_container.strip() or None
    try:
        summary = run_live_docker_backup(
            repo_root=_REPO_ROOT,
            key_file=args.key_file,
            backup_dir=args.backup_dir,
            app_container=args.app_container,
            postgres_container=pg_container,
            min_free_bytes=args.min_free_bytes,
        )
        print(json.dumps(summary, indent=2))
        return 0
    except BackupAutomationError as exc:
        print(
            json.dumps(
                {"status": "error", "error": scrub_log_text(str(exc))},
                indent=2,
            ),
            file=sys.stderr,
        )
        return exc.exit_code
    except Exception as exc:
        print(
            json.dumps(
                {"status": "error", "error": scrub_log_text(str(exc))},
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_VALIDATION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
