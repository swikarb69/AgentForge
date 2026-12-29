"""Global pytest fixtures ensuring clean per-test rate-limiter isolation."""

from __future__ import annotations

from collections.abc import Generator

import pytest

from backend.app.core.rate_limit import reset_rate_limit_store


@pytest.fixture(autouse=True)
def _isolate_rate_limit_counters() -> Generator[None]:
    """Reset in-memory rate-limit counters before each test to prevent bleed."""
    reset_rate_limit_store()
    yield
    reset_rate_limit_store()
