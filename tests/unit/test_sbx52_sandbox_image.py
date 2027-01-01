"""Regression checks ensuring sandbox Dockerfile matches PROFILE_COMMAND_MAP."""

from __future__ import annotations

import re
from pathlib import Path

from backend.app.execution.models import VerificationProfile
from backend.app.execution.policy import PROFILE_COMMAND_MAP

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_sandbox_dockerfile_pins_required_verification_tools() -> None:
    """Verify sandbox/Dockerfile installs pinned pytest & ruff as non-root user."""
    dockerfile = (_REPO_ROOT / "sandbox" / "Dockerfile").read_text(encoding="utf-8")

    # Non-root user 10001 preserved
    assert "useradd -u 10001 -g sandboxuser" in dockerfile
    assert "USER sandboxuser" in dockerfile

    # Pinned versions aligned with PROFILE_COMMAND_MAP commands
    assert PROFILE_COMMAND_MAP[VerificationProfile.PYTHON_UNIT_TESTS][0] == "pytest"
    assert PROFILE_COMMAND_MAP[VerificationProfile.PYTHON_QUALITY_CHECKS][0] == "ruff"
    assert re.search(r"pytest==\d+\.\d+\.\d+", dockerfile)
    assert re.search(r"ruff==\d+\.\d+\.\d+", dockerfile)
    assert "--no-cache-dir" in dockerfile
    assert "RUFF_CACHE_DIR=/tmp/.ruff_cache" in dockerfile
    assert "PYTHONPATH=/sandbox/workspace" in dockerfile
