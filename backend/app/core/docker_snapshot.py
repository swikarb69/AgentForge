"""Non-destructive live Docker volume & PostgreSQL snapshot staging for DR backups.

Extracts consistent snapshots from running AgentForge containers into a secure
temporary host staging directory (automatically deleted after encryption):
- AgentForge SQLite DB (including committed WAL pages via sqlite3.Connection.backup)
- AgentForge persistent artifacts & workspaces volumes
- Keycloak PostgreSQL database via logical ``pg_dump --format=custom``
- Non-secret Compose / Keycloak / Nginx / monitoring configuration files

Never stops, restarts, removes, or mutates running containers or live volumes,
and never handles or outputs database credentials, tokens, or TLS private keys.
"""

from __future__ import annotations

import re
import shutil
import subprocess  # noqa: S404  # nosec B404
import tempfile
from pathlib import Path
from typing import Any

from backend.app.core.backup_automation import (
    DEFAULT_BACKUP_DIR,
    DEFAULT_MIN_FREE_BYTES,
    EXIT_VALIDATION_ERROR,
    BackupAutomationError,
    build_unique_bundle_path,
    run_automated_backup,
)

_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_POSIX_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")

DEFAULT_CONFIG_RELATIVE_PATHS: tuple[str, ...] = (
    "docker-compose.yml",
    "docker-compose.prod.yml",
    "docker-compose.frontend.yml",
    "docker-compose.keycloak.yml",
    "deploy/keycloak/agentforge-realm.json",
    "deploy/nginx",
    "deploy/monitoring",
    "deploy/secrets/docker-compose.secrets.example.yml",
)

_CONTAINER_SQLITE_STREAM_SCRIPT = """
import pathlib, sqlite3, sys, tempfile
src_path = pathlib.Path(sys.argv[1])
if not src_path.is_file():
    sys.stderr.write(f"Source DB missing: {src_path}\\n")
    sys.exit(2)
with tempfile.TemporaryDirectory(prefix="af_sqlite_snap_") as tmp_dir:
    dst_path = pathlib.Path(tmp_dir) / "snap.db"
    src = sqlite3.connect(str(src_path), timeout=30.0)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    chk = sqlite3.connect(f"file:{dst_path}?mode=ro", uri=True)
    try:
        res = str(chk.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        chk.close()
    if res.lower() != "ok":
        sys.stderr.write(f"SQLite snapshot integrity_check failed: {res}\\n")
        sys.exit(3)
    sys.stdout.buffer.write(dst_path.read_bytes())
"""


def _validate_container_name(name: str) -> str:
    cleaned = name.strip()
    if not _CONTAINER_NAME_RE.fullmatch(cleaned):
        raise BackupAutomationError(
            f"Invalid Docker container name: {name!r}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    return cleaned


def _validate_container_path(path: str) -> str:
    cleaned = path.strip()
    if not _POSIX_PATH_RE.fullmatch(cleaned) or ".." in cleaned.split("/"):
        raise BackupAutomationError(
            f"Invalid container POSIX path: {path!r}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    return cleaned


def _resolve_docker_binary() -> str:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise BackupAutomationError(
            "Docker CLI binary not found on PATH.",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    return docker_bin


def snapshot_container_sqlite(
    *,
    container: str,
    container_db_path: str,
    dest_db: Path,
    docker_bin: str | None = None,
    timeout_seconds: float = 60.0,
) -> Path:
    """Stream an online WAL-consistent SQLite snapshot from a running container."""
    safe_container = _validate_container_name(container)
    safe_path = _validate_container_path(container_db_path)
    bin_path = docker_bin or _resolve_docker_binary()

    cmd = [
        bin_path,
        "exec",
        "-i",
        safe_container,
        "python",
        "-",
        safe_path,
    ]
    proc = subprocess.run(  # noqa: S603  # nosec B603
        cmd,
        input=_CONTAINER_SQLITE_STREAM_SCRIPT.encode("utf-8"),
        capture_output=True,
        check=False,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0 or not proc.stdout:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise BackupAutomationError(
            f"Container SQLite snapshot failed ({safe_container}): "
            f"{err_msg or f'exit={proc.returncode}'}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    if not proc.stdout.startswith(b"SQLite format 3\x00"):
        raise BackupAutomationError(
            "Container SQLite snapshot did not return valid SQLite header.",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    dest_db.parent.mkdir(parents=True, exist_ok=True)
    dest_db.write_bytes(proc.stdout)
    return dest_db


def copy_container_directory(
    *,
    container: str,
    container_dir_path: str,
    dest_dir: Path,
    docker_bin: str | None = None,
    timeout_seconds: float = 60.0,
) -> Path:
    """Copy a persistent volume directory cleanly out of a container via docker cp."""
    safe_container = _validate_container_name(container)
    safe_path = _validate_container_path(container_dir_path).rstrip("/")
    bin_path = docker_bin or _resolve_docker_binary()

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    cmd = [
        bin_path,
        "cp",
        f"{safe_container}:{safe_path}/.",
        str(dest_dir),
    ]
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(  # noqa: S603  # nosec B603
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0:
        raise BackupAutomationError(
            f"Container directory copy failed ({safe_container}:{safe_path}): "
            f"{proc.stderr.strip() or f'exit={proc.returncode}'}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    return dest_dir


def snapshot_container_postgres(
    *,
    container: str,
    dest_dump: Path,
    docker_bin: str | None = None,
    timeout_seconds: float = 120.0,
) -> Path:
    """Run non-destructive pg_dump --format=custom inside Keycloak Postgres."""
    safe_container = _validate_container_name(container)
    bin_path = docker_bin or _resolve_docker_binary()

    dump_cmd = (
        'pg_dump -U "${POSTGRES_USER:-postgres}" '
        '-d "${POSTGRES_DB:-keycloak}" '
        "--format=custom --no-owner --no-privileges"
    )
    cmd = [bin_path, "exec", safe_container, "sh", "-c", dump_cmd]
    proc = subprocess.run(  # noqa: S603  # nosec B603
        cmd,
        capture_output=True,
        check=False,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0 or not proc.stdout:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise BackupAutomationError(
            f"Keycloak PostgreSQL logical dump failed ({safe_container}): "
            f"{err_msg or f'exit={proc.returncode}'}",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    if not proc.stdout.startswith(b"PGDMP"):
        raise BackupAutomationError(
            "PostgreSQL logical dump missing expected PGDMP custom-format header.",
            exit_code=EXIT_VALIDATION_ERROR,
        )
    dest_dump.parent.mkdir(parents=True, exist_ok=True)
    dest_dump.write_bytes(proc.stdout)
    return dest_dump


def collect_non_secret_config_paths(repo_root: Path) -> list[Path]:
    """Collect existing non-secret Compose, Keycloak realm, and Nginx paths."""
    resolved_root = repo_root.resolve()
    paths: list[Path] = []
    for rel in DEFAULT_CONFIG_RELATIVE_PATHS:
        candidate = (resolved_root / rel).resolve()
        if candidate.is_relative_to(resolved_root) and candidate.exists():
            paths.append(candidate)
    return paths


def run_live_docker_backup(
    *,
    repo_root: Path,
    key_file: Path | None = None,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    app_container: str = "agentforge-app",
    app_db_path: str = "/app/agentforge-storage/agentforge.db",
    app_artifacts_path: str = "/app/agentforge-artifacts",
    app_workspaces_path: str = "/app/agentforge-workspaces",
    postgres_container: str | None = "agentforge-kc-postgres-iso",
    include_configs: bool = True,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
) -> dict[str, Any]:
    """Stage live container snapshots into ephemeral dir and create encrypted bundle."""
    docker_bin = _resolve_docker_binary()
    config_paths = (
        collect_non_secret_config_paths(repo_root) if include_configs else None
    )

    with tempfile.TemporaryDirectory(prefix="af_live_docker_stage_") as stage_raw:
        stage_dir = Path(stage_raw)
        staged_db = snapshot_container_sqlite(
            container=app_container,
            container_db_path=app_db_path,
            dest_db=stage_dir / "agentforge.db",
            docker_bin=docker_bin,
        )
        staged_artifacts = copy_container_directory(
            container=app_container,
            container_dir_path=app_artifacts_path,
            dest_dir=stage_dir / "artifacts",
            docker_bin=docker_bin,
        )
        staged_workspaces = copy_container_directory(
            container=app_container,
            container_dir_path=app_workspaces_path,
            dest_dir=stage_dir / "workspaces",
            docker_bin=docker_bin,
        )
        staged_kc_dump: Path | None = None
        if postgres_container:
            staged_kc_dump = snapshot_container_postgres(
                container=postgres_container,
                dest_dump=stage_dir / "keycloak-postgres-iso.pgdump",
                docker_bin=docker_bin,
            )

        backup_dir.mkdir(parents=True, exist_ok=True)
        target_bundle = build_unique_bundle_path(
            backup_dir, prefix="agentforge-live-docker"
        )
        result = run_automated_backup(
            source_db=staged_db,
            backup_dir=backup_dir,
            artifacts_dir=staged_artifacts,
            workspaces_dir=staged_workspaces,
            keycloak_dump_file=staged_kc_dump,
            config_paths=config_paths,
            key_file=key_file,
            output_bundle=target_bundle,
            min_free_bytes=min_free_bytes,
        )
        result["snapshot_sources"] = {
            "app_container": _validate_container_name(app_container),
            "app_db_path": _validate_container_path(app_db_path),
            "app_artifacts_path": _validate_container_path(app_artifacts_path),
            "app_workspaces_path": _validate_container_path(app_workspaces_path),
            "postgres_container": (
                _validate_container_name(postgres_container)
                if postgres_container
                else None
            ),
            "plaintext_staging_cleaned": True,
        }
        return result
