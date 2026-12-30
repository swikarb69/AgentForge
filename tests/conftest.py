"""Global pytest fixtures ensuring clean per-test rate-limiter isolation."""

from __future__ import annotations

import os
from collections.abc import Generator

import pytest

from backend.app.core.config import is_forbidden_db_path, settings
from backend.app.core.rate_limit import get_rate_limit_store, reset_rate_limit_store


@pytest.fixture(autouse=True)
def _isolate_rate_limit_counters() -> Generator[None]:
    """Reset rate-limit counters and enforce fail-closed protected DB guards."""
    forbidden = os.environ.get("AGENTFORGE_FORBIDDEN_DB_PATH", "").strip()
    if forbidden:
        db_url = settings.DATABASE_URL
        raw_db = (
            db_url[len("sqlite:///") :] if db_url.startswith("sqlite:///") else db_url
        )
        if is_forbidden_db_path(raw_db):
            raise RuntimeError(
                "Test isolation violation: settings.DATABASE_URL resolves "
                f"to protected DB '{raw_db}'."
            )
    reset_rate_limit_store()
    yield
    if forbidden and is_forbidden_db_path(get_rate_limit_store().db_target):
        raise RuntimeError(
            "Test isolation violation: rate-limit store targeted protected DB."
        )
    reset_rate_limit_store()
