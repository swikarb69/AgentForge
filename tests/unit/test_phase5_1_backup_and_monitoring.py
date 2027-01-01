"""Phase 5.1 Stage E & Stage F isolated tests: backup automation & monitoring."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from backend.app.core.backup_automation import (
    EXIT_DISK_SPACE_ERROR,
    EXIT_LOCK_CONFLICT,
    EXIT_VALIDATION_ERROR,
    EXIT_VERIFICATION_ERROR,
    BackupAutomationError,
    _exclusive_backup_lock,
)
from backend.app.core.docker_snapshot import run_live_docker_backup
from backend.app.core.telemetry import (
    MetricsResponse,
    OperationalMetrics,
    SystemMetrics,
    WorkflowMetrics,
    format_prometheus_metrics,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_key(tmp_path: Path, value: str = "Phase51-Test-Key-Material-2027!!") -> Path:
    key_file = tmp_path / "backup.key"
    key_file.write_text(value, encoding="utf-8")
    return key_file


@pytest.mark.skipif(
    platform.system() != "Windows",
    reason="PowerShell Task Scheduler installer targets Windows host.",
)
def test_install_backup_task_targets_live_docker_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    """Verify installer defaults to live_docker_backup.py & never embeds secrets."""
    key_file = _make_key(tmp_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    ps_bin = shutil.which("powershell") or "powershell"
    proc = subprocess.run(  # noqa: S603
        [
            ps_bin,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(_REPO_ROOT / "scripts" / "install_backup_task.ps1"),
            "-BackupDir",
            str(backup_dir),
            "-KeyFile",
            str(key_file),
            "-InspectOnly",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "TargetMode        : LiveDocker" in out
    assert "live_docker_backup.py" in out
    assert "agentforge-app" in out
    assert "agentforge-kc-postgres-iso" in out
    assert "--source-db" not in out
    assert "Phase51-Test-Key-Material-2027!!" not in out
    assert "IgnoreNew" in out


@pytest.mark.skipif(
    platform.system() != "Windows",
    reason="PowerShell Task Scheduler installer targets Windows host.",
)
def test_install_backup_task_python_resolution_validation_and_fallbacks(
    tmp_path: Path,
) -> None:
    """Verify explicit -PythonExe preference, Python314 rejection, and safe errors."""
    key_material = "Installer-Resolution-Key-Material-2027!"  # noqa: S105
    key_file = _make_key(tmp_path, value=key_material)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    ps_bin = shutil.which("powershell") or "powershell"
    installer = str(_REPO_ROOT / "scripts" / "install_backup_task.ps1")

    # 1. Explicit valid -PythonExe is preferred and validated
    explicit_ok = subprocess.run(  # noqa: S603
        [
            ps_bin,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            installer,
            "-BackupDir",
            str(backup_dir),
            "-KeyFile",
            str(key_file),
            "-PythonExe",
            sys.executable,
            "-InspectOnly",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert explicit_ok.returncode == 0, explicit_ok.stderr
    assert f"Execute           : {Path(sys.executable).resolve()}" in explicit_ok.stdout
    assert "PythonResolution  : Explicit (-PythonExe)" in explicit_ok.stdout
    assert key_material not in explicit_ok.stdout + explicit_ok.stderr

    # 2. Missing explicit -PythonExe fails closed without silent fallback
    missing_python = tmp_path / "missing-python.exe"
    explicit_missing = subprocess.run(  # noqa: S603
        [
            ps_bin,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            installer,
            "-BackupDir",
            str(backup_dir),
            "-KeyFile",
            str(key_file),
            "-PythonExe",
            str(missing_python),
            "-InspectOnly",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert explicit_missing.returncode != 0
    assert "failed validation" in explicit_missing.stderr.lower()
    assert key_material not in explicit_missing.stdout + explicit_missing.stderr

    # 3. Incomplete explicit interpreter (e.g. C:\Python314\python.exe) is rejected
    py314 = Path(r"C:\Python314\python.exe")
    if py314.is_file():
        explicit_py314 = subprocess.run(  # noqa: S603
            [
                ps_bin,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                installer,
                "-BackupDir",
                str(backup_dir),
                "-KeyFile",
                str(key_file),
                "-PythonExe",
                str(py314),
                "-InspectOnly",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert explicit_py314.returncode != 0
        assert "missing required module" in explicit_py314.stderr.lower()
        assert key_material not in explicit_py314.stdout + explicit_py314.stderr

    # 4. Auto-discovery skips incomplete C:\Python314 / bad PATH stubs
    stub_dir = tmp_path / "bad_path"
    stub_dir.mkdir()
    (stub_dir / "python.cmd").write_text("@echo off\r\nexit /b 1\r\n", encoding="utf-8")
    valid_dir = str(Path(sys.executable).resolve().parent)
    ps_dir = str(Path(ps_bin).resolve().parent)
    path_parts = [str(stub_dir)]
    if py314.is_file():
        path_parts.append(str(py314.parent))
    path_parts.extend([valid_dir, ps_dir])
    env_skipped = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_PYTHON_EXE"}
    }
    env_skipped["PATH"] = os.pathsep.join(path_parts)

    auto_skip = subprocess.run(  # noqa: S603
        [
            ps_bin,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            installer,
            "-BackupDir",
            str(backup_dir),
            "-KeyFile",
            str(key_file),
            "-SkipWellKnownPythonPaths",
            "-InspectOnly",
        ],
        capture_output=True,
        text=True,
        env=env_skipped,
        check=False,
        timeout=30,
    )
    assert auto_skip.returncode == 0, auto_skip.stderr
    assert f"Execute           : {Path(sys.executable).resolve()}" in auto_skip.stdout
    assert "PythonResolution  : Auto-validated" in auto_skip.stdout
    if py314.is_file():
        assert str(py314) not in auto_skip.stdout

    # 5. Safe explicit failure when no valid Python interpreter exists anywhere
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    env_none = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_PYTHON_EXE"}
    }
    none_parts = [str(stub_dir)]
    if py314.is_file():
        none_parts.append(str(py314.parent))
    none_parts.append(ps_dir)
    env_none["PATH"] = os.pathsep.join(none_parts)

    no_valid = subprocess.run(  # noqa: S603
        [
            ps_bin,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            installer,
            "-RepoRoot",
            str(empty_repo),
            "-BackupDir",
            str(backup_dir),
            "-KeyFile",
            str(key_file),
            "-SkipWellKnownPythonPaths",
            "-InspectOnly",
        ],
        capture_output=True,
        text=True,
        env=env_none,
        check=False,
        timeout=30,
    )
    assert no_valid.returncode != 0
    assert "no validated python executable" in no_valid.stderr.lower()
    assert "-pythonexe" in no_valid.stderr.lower()
    assert key_material not in no_valid.stdout + no_valid.stderr


def test_live_docker_backup_docker_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify fail-closed behavior and exit code when Docker is unavailable."""
    key_file = _make_key(tmp_path)
    backup_dir = tmp_path / "backups"

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(BackupAutomationError) as exc_missing_bin:
        run_live_docker_backup(
            repo_root=_REPO_ROOT, key_file=key_file, backup_dir=backup_dir
        )
    assert exc_missing_bin.value.exit_code == EXIT_VALIDATION_ERROR

    monkeypatch.setattr(shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Cannot connect to Docker daemon"
        ),
    )
    with pytest.raises(BackupAutomationError) as exc_daemon_down:
        run_live_docker_backup(
            repo_root=_REPO_ROOT, key_file=key_file, backup_dir=backup_dir
        )
    assert exc_daemon_down.value.exit_code == EXIT_VALIDATION_ERROR
    assert "unavailable" in str(exc_daemon_down.value).lower()


def test_live_docker_backup_missing_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify missing or stopped target container aborts cleanly before staging."""
    key_file = _make_key(tmp_path)
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(shutil, "which", lambda _name: "docker")

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, stdout="27.0.0\n", stderr="")
        if cmd[1] == "inspect" and "agentforge-app" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Error: No such object: agentforge-app"
            )
        raise AssertionError(f"Staging should not execute for missing container: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    with pytest.raises(BackupAutomationError) as exc_info:
        run_live_docker_backup(
            repo_root=_REPO_ROOT, key_file=key_file, backup_dir=backup_dir
        )
    assert exc_info.value.exit_code == EXIT_VALIDATION_ERROR
    assert "agentforge-app" in str(exc_info.value)


def test_live_docker_backup_duplicate_execution_and_missing_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify duplicate lock conflict and missing backup destination fail cleanly."""
    key_file = _make_key(tmp_path)

    # 1. Missing unmounted drive root or unwritable file parent
    file_blocker = tmp_path / "not_a_directory"
    file_blocker.write_text("occupied", encoding="utf-8")
    with pytest.raises(BackupAutomationError) as bad_dest:
        run_live_docker_backup(
            repo_root=_REPO_ROOT,
            key_file=key_file,
            backup_dir=file_blocker / "backups",
        )
    assert bad_dest.value.exit_code == EXIT_VALIDATION_ERROR

    # 2. Active lock prevents overlapping execution BEFORE staging snapshots
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setattr(shutil, "which", lambda _name: "docker")

    def _ready_only(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, stdout="27.0.0\n", stderr="")
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        raise AssertionError(f"Lock must reject overlap before staging: {cmd}")

    monkeypatch.setattr(subprocess, "run", _ready_only)
    lock_path = backup_dir / ".agentforge-backup.lock"
    with _exclusive_backup_lock(lock_path):
        with pytest.raises(BackupAutomationError) as lock_exc:
            run_live_docker_backup(
                repo_root=_REPO_ROOT, key_file=key_file, backup_dir=backup_dir
            )
        assert lock_exc.value.exit_code == EXIT_LOCK_CONFLICT


def test_live_docker_backup_failure_secret_redaction_and_cli_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify CLI stderr secret scrubbing and deterministic exit codes."""
    key_secret = "Super-Secret-Key-Material-2027-NoLeak!"  # noqa: S105
    key_file = _make_key(tmp_path, value=key_secret)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    # 1. Backup failure containing sensitive token string must be scrubbed
    monkeypatch.setattr(shutil, "which", lambda _name: "docker")

    synthetic_bearer = "eyJhbGciOiJSUzI1NiJ9" + ".abcdef"
    synthetic_api_key = "AIza" + "SyAbCdEfGhIjKlMnOpQrStUvWxYz123456"

    def _failing_exec(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, stdout="27.0.0\n", stderr="")
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[1] == "exec":
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout=b"",
                stderr=(
                    f"sqlite err Authorization: Bearer {synthetic_bearer} "
                    f"{synthetic_api_key}"
                ).encode(),
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", _failing_exec)
    with pytest.raises(BackupAutomationError) as exec_fail:
        run_live_docker_backup(
            repo_root=_REPO_ROOT, key_file=key_file, backup_dir=backup_dir
        )
    assert exec_fail.value.exit_code == EXIT_VALIDATION_ERROR
    err_str = str(exec_fail.value)
    assert synthetic_bearer not in err_str
    assert synthetic_api_key not in err_str
    assert "[REDACTED]" in err_str

    # 2. Subprocess CLI check for lock conflict exit=3 & missing keyfile exit=2
    monkeypatch.undo()
    cli_missing_key = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "live_docker_backup.py"),
            "--backup-dir",
            str(backup_dir),
            "--key-file",
            str(tmp_path / "does-not-exist.key"),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "AGENTFORGE_DISABLE_DOTENV": "1"},
        check=False,
    )
    assert cli_missing_key.returncode == EXIT_VALIDATION_ERROR
    assert json.loads(cli_missing_key.stderr)["status"] == "error"

    assert EXIT_DISK_SPACE_ERROR == 4
    assert EXIT_VERIFICATION_ERROR == 5


def test_monitoring_alert_rules_cover_all_operational_domains_and_metrics() -> None:
    """Validate Prometheus alerts YAML syntax, severities, and metric alignment."""
    alerts_path = _REPO_ROOT / "deploy" / "monitoring" / "prometheus-alerts.yml"
    parsed = yaml.safe_load(alerts_path.read_text(encoding="utf-8"))
    groups = parsed["groups"]
    assert len(groups) >= 1
    rules = groups[0]["rules"]
    names = {rule["alert"]: rule for rule in rules}

    expected_alerts = {
        "AgentForgeBackendDown",
        "AgentForgePublicEdgeUnavailable",
        "AgentForgeTLSCertificateExpiringSoon",
        "AgentForgeTLSCertificateCritical",
        "AgentForgeExecutionBrokerFailures",
        "AgentForgeAuthFailuresSpike",
        "AgentForgeRateLimitRejectionsSpike",
        "AgentForgeHostDiskWarning",
        "AgentForgeHostDiskCritical",
        "AgentForgeContainerRestartDetected",
        "AgentForgeBackupStale",
        "AgentForgeBackupIntegrityFailed",
        "AgentForgeRestoreFailureDetected",
    }
    assert expected_alerts.issubset(names.keys())
    for rule in rules:
        assert rule["labels"]["severity"] in {"warning", "critical"}
        assert "summary" in rule["annotations"]
        assert "description" in rule["annotations"]
        assert rule["expr"].strip()

    rendered = format_prometheus_metrics(
        MetricsResponse(
            timestamp="2027-01-01T00:00:00+00:00",
            workflows=WorkflowMetrics(),
            system=SystemMetrics(
                uptime_seconds=10.0,
                python_version="3.13.0",
                process_id=1,
                platform="Linux",
            ),
            operations=OperationalMetrics(),
        )
    )
    for app_metric in (
        "agentforge_uptime_seconds",
        "agentforge_broker_failures_total",
        "agentforge_auth_failures_total",
        "agentforge_authz_denials_total",
        "agentforge_rate_limit_rejections_total",
        "agentforge_workflow_failure_rate_percentage",
        "agentforge_workflows_total",
    ):
        assert app_metric in rendered
