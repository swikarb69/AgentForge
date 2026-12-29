"""Structured application logging with mandatory secret redaction."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from backend.app.core.telemetry import get_correlation_id

_LOG_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{16,}"),
    re.compile(r"ghp_[0-9A-Za-z]{20,}"),
    re.compile(r"github_pat_[0-9A-Za-z_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z_-]{16,}"),
    re.compile(r"(Bearer\s+)[0-9A-Za-z._-]{12,}", re.IGNORECASE),
    re.compile(r"(agentforge_session=)[^;\s]+", re.IGNORECASE),
    re.compile(r"(agentforge_oidc_state=)[^;\s]+", re.IGNORECASE),
)


def scrub_log_text(raw: str) -> str:
    """Redact credentials, tokens, and session cookies from log output."""
    text = raw
    for pattern in _LOG_SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(r"\1[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    return text


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs credentials from rendered log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = scrub_log_text(rendered)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
        except Exception:
            record.msg = "[UNFORMATTABLE LOG MESSAGE]"
            record.args = ()
        return True


class StructuredJsonFormatter(logging.Formatter):
    """JSON log formatter embedding timestamp, level, correlation ID, and message."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": get_correlation_id(),
            "message": scrub_log_text(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = scrub_log_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=True)


def configure_logging(*, level: str = "INFO", log_format: str = "text") -> None:
    """Configure root logger with redaction and optional structured JSON output."""
    root = logging.getLogger()
    numeric_level = getattr(logging, level.strip().upper(), logging.INFO)
    root.setLevel(numeric_level)

    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)

    use_json = log_format.strip().lower() == "json"
    formatter: logging.Formatter = (
        StructuredJsonFormatter()
        if use_json
        else logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )
    redactor = RedactingLogFilter()

    for log_handler in root.handlers:
        log_handler.setFormatter(formatter)
        if not any(isinstance(f, RedactingLogFilter) for f in log_handler.filters):
            log_handler.addFilter(redactor)
