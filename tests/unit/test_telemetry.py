"""Unit tests for telemetry, readiness probe, and correlation ID tracing."""

from collections.abc import Generator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.app.core.config import settings
from backend.app.main import app
from backend.app.orchestration.states import WorkflowStatus


@pytest.fixture
def client() -> Generator[TestClient]:
    """Provide a TestClient with clean default settings."""
    orig_auth_enabled = settings.API_KEY_AUTH_ENABLED
    orig_api_key = settings.API_KEY
    orig_backend = settings.STORAGE_BACKEND

    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        settings.API_KEY_AUTH_ENABLED = orig_auth_enabled
        settings.API_KEY = orig_api_key
        settings.STORAGE_BACKEND = orig_backend


def test_get_readiness_healthy(client: TestClient) -> None:
    """Verify /api/v1/ready returns 200 with structured component checks."""
    response = client.get("/api/v1/ready")
    assert response.status_code == 200
    data = response.json()

    assert data["ready"] is True
    assert "timestamp" in data
    assert data["environment"] == settings.ENVIRONMENT
    assert "checks" in data

    checks = data["checks"]
    assert "storage" in checks
    assert checks["storage"]["status"] == "ok"
    assert "docker_sandbox" in checks
    assert "configuration" in checks
    assert checks["configuration"]["status"] == "ok"


def test_get_readiness_storage_failure_returns_503(client: TestClient) -> None:
    """Verify /api/v1/ready returns 503 when storage backend is down."""
    mock_store = AsyncMock()
    mock_store.count.side_effect = RuntimeError("Database connection refused")

    with patch(
        "backend.app.orchestration.storage.create_workflow_store",
        return_value=mock_store,
    ):
        response = client.get("/api/v1/ready")
        assert response.status_code == 503
        data = response.json()
        assert data["ready"] is False
        assert data["checks"]["storage"]["status"] == "error"
        assert "Database connection refused" in data["checks"]["storage"]["message"]


def test_get_metrics_reflects_workflow_counts(client: TestClient) -> None:
    """Verify /api/v1/metrics provides accurate workflow execution stats."""
    mock_store = AsyncMock()

    async def mock_count(status: WorkflowStatus | None = None) -> int:
        if status is None:
            return 3
        if status in (
            WorkflowStatus.RUNNING,
            WorkflowStatus.COMPLETED,
            WorkflowStatus.FAILED,
        ):
            return 1
        return 0

    mock_store.count.side_effect = mock_count

    with patch(
        "backend.app.orchestration.storage.create_workflow_store",
        return_value=mock_store,
    ):
        response = client.get("/api/v1/metrics")
        assert response.status_code == 200
        data = response.json()

        assert "workflows" in data
        wf = data["workflows"]
        assert wf["total_workflows"] == 3
        assert wf["active_workflows"] == 1
        assert wf["completed_workflows"] == 1
        assert wf["failed_workflows"] == 1
        assert wf["failure_rate_percentage"] == round(1 / 3 * 100.0, 2)

        assert "system" in data
        sys = data["system"]
        assert sys["uptime_seconds"] >= 0.0
        assert "python_version" in sys
        assert sys["process_id"] > 0
        assert "platform" in sys


def test_correlation_id_auto_generated(client: TestClient) -> None:
    """Verify request without correlation ID gets auto-assigned UUID."""
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert "x-correlation-id" in response.headers
    assert "x-request-id" in response.headers
    assert len(response.headers["x-correlation-id"]) > 10


def test_correlation_id_propagated_from_header(client: TestClient) -> None:
    """Verify client-supplied X-Correlation-ID is echoed in response."""
    custom_id = "trace-client-12345-abcde"
    response = client.get(
        "/api/v1/health",
        headers={"x-correlation-id": custom_id},
    )
    assert response.status_code == 200
    assert response.headers.get("x-correlation-id") == custom_id
    assert response.headers.get("x-request-id") == custom_id


def test_correlation_id_on_unauthorized_error(client: TestClient) -> None:
    """Verify correlation ID and security headers exist on 401 response."""
    settings.API_KEY_AUTH_ENABLED = True
    settings.API_KEY = SecretStr("correct-api-key")

    response = client.get(
        "/api/v1/workflows",
        headers={"x-correlation-id": "unauth-trace-id"},
    )
    assert response.status_code == 401
    assert response.headers.get("x-correlation-id") == "unauth-trace-id"
    assert response.headers.get("x-frame-options") == "DENY"


def test_ready_and_metrics_exempt_from_api_key_auth(
    client: TestClient,
) -> None:
    """Verify ready and metrics probes are accessible without API key."""
    settings.API_KEY_AUTH_ENABLED = True
    settings.API_KEY = SecretStr("correct-api-key")

    resp_ready = client.get("/api/v1/ready")
    assert resp_ready.status_code in (200, 503)

    resp_metrics = client.get("/api/v1/metrics")
    assert resp_metrics.status_code == 200
    assert "operations" in resp_metrics.json()


def test_readiness_probes_execution_broker_and_oidc(client: TestClient) -> None:
    """Verify /api/v1/ready probes HTTP execution broker and OIDC readiness cleanly."""
    orig_broker = settings.EXECUTION_BROKER_URL
    orig_oidc = settings.OIDC_ENABLED
    orig_issuer = settings.OIDC_ISSUER_URL
    try:
        settings.EXECUTION_BROKER_URL = "http://execution-broker:8001"
        settings.OIDC_ENABLED = True
        settings.OIDC_ISSUER_URL = "https://sso.example.com/realms/agentforge"

        with patch(
            "backend.app.execution.docker_runner.BrokerDockerClient.is_available",
            return_value=True,
        ):
            resp = client.get("/api/v1/ready")
            assert resp.status_code == 200
            data = resp.json()
            assert data["checks"]["docker_sandbox"]["status"] == "ok"
            assert data["checks"]["docker_sandbox"]["details"]["mode"] == "broker"
            assert data["checks"]["oidc"]["status"] == "ok"
    finally:
        settings.EXECUTION_BROKER_URL = orig_broker
        settings.OIDC_ENABLED = orig_oidc
        settings.OIDC_ISSUER_URL = orig_issuer


def test_structured_logging_scrubs_secrets() -> None:
    """Verify structured log formatter and filter never emit credentials or cookies."""
    import json
    import logging

    from backend.app.core.logging_config import (
        RedactingLogFilter,
        StructuredJsonFormatter,
    )

    formatter = StructuredJsonFormatter()
    redactor = RedactingLogFilter()
    record = logging.LogRecord(
        name="agentforge.test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg=(
            "Auth header Bearer eyJhbGciOiJSUzI1NiJ9.abcdef123456 failed with "
            "key AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456 and cookie "
            "agentforge_session=raw-session-secret-value"
        ),
        args=(),
        exc_info=None,
    )
    redactor.filter(record)
    rendered = formatter.format(record)
    parsed = json.loads(rendered)
    assert "eyJhbGciOiJSUzI1NiJ9" not in parsed["message"]
    assert "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456" not in parsed["message"]
    assert "raw-session-secret-value" not in parsed["message"]
    assert "[REDACTED]" in parsed["message"]


def test_production_metrics_requires_auth_unless_opted_in(client: TestClient) -> None:
    """Verify /api/v1/metrics requires auth in production unless explicitly enabled."""
    orig_env = settings.ENVIRONMENT
    orig_pub_metrics = settings.PUBLIC_METRICS_ENABLED
    orig_key = settings.API_KEY
    orig_auth = settings.API_KEY_AUTH_ENABLED
    try:
        settings.ENVIRONMENT = "production"
        settings.PUBLIC_METRICS_ENABLED = False
        settings.API_KEY_AUTH_ENABLED = True
        settings.API_KEY = SecretStr("metrics-prod-key")

        assert client.get("/api/v1/metrics").status_code == 401
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/ready").status_code in (200, 503)

        authed = client.get(
            "/api/v1/metrics", headers={"X-API-Key": "metrics-prod-key"}
        )
        assert authed.status_code == 200

        settings.PUBLIC_METRICS_ENABLED = True
        assert client.get("/api/v1/metrics").status_code == 200
        assert client.get("/api/v1/metrics/prometheus").status_code == 200
    finally:
        settings.ENVIRONMENT = orig_env
        settings.PUBLIC_METRICS_ENABLED = orig_pub_metrics
        settings.API_KEY = orig_key
        settings.API_KEY_AUTH_ENABLED = orig_auth


def test_prometheus_metrics_endpoint_auth_and_format(client: TestClient) -> None:
    """Verify Prometheus metrics exposition & fail-closed production auth."""
    orig_env = settings.ENVIRONMENT
    orig_pub_metrics = settings.PUBLIC_METRICS_ENABLED
    orig_key = settings.API_KEY
    orig_auth = settings.API_KEY_AUTH_ENABLED
    try:
        dev_resp = client.get("/api/v1/metrics/prometheus")
        assert dev_resp.status_code == 200
        assert "text/plain" in dev_resp.headers["content-type"]
        body = dev_resp.text
        assert "agentforge_workflows_total" in body
        assert "agentforge_auth_failures_total" in body
        assert "agentforge_broker_failures_total" in body

        settings.ENVIRONMENT = "production"
        settings.PUBLIC_METRICS_ENABLED = False
        settings.API_KEY_AUTH_ENABLED = True
        settings.API_KEY = SecretStr("prom-secret-token-value")

        assert client.get("/api/v1/metrics/prometheus").status_code == 401
        authed = client.get(
            "/api/v1/metrics/prometheus",
            headers={"X-API-Key": "prom-secret-token-value"},
        )
        assert authed.status_code == 200
        assert "prom-secret-token-value" not in authed.text
    finally:
        settings.ENVIRONMENT = orig_env
        settings.PUBLIC_METRICS_ENABLED = orig_pub_metrics
        settings.API_KEY = orig_key
        settings.API_KEY_AUTH_ENABLED = orig_auth


@pytest.mark.anyio
async def test_broker_lifespan_configures_json_redacting_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify execution broker lifespan initializes JSON logging and scrubs secrets."""
    import logging

    from backend.app.core.logging_config import StructuredJsonFormatter
    from backend.app.execution.broker import broker_app, broker_lifespan

    monkeypatch.setattr(settings, "LOG_FORMAT", "json")
    monkeypatch.setattr(
        settings, "EXECUTION_BROKER_AUTH_TOKEN", SecretStr("broker-test-secret")
    )
    async with broker_lifespan(broker_app):
        root = logging.getLogger()
        assert any(
            isinstance(h.formatter, StructuredJsonFormatter) for h in root.handlers
        )


def test_readiness_production_uses_broker_without_local_docker_cli(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify production /api/v1/ready probes broker without Docker CLI."""
    import httpx

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "HOST_EXECUTION_FALLBACK_ALLOWED", False)
    monkeypatch.setattr(settings, "AUTO_MERGE_ALLOWED", False)
    monkeypatch.setattr(settings, "DOCKER_CONTAINER_GATEKEEPER_ENFORCED", True)
    monkeypatch.setattr(
        settings, "EXECUTION_BROKER_URL", "http://execution-broker:8001"
    )
    monkeypatch.setattr(
        settings, "EXECUTION_BROKER_AUTH_TOKEN", SecretStr("broker-prod-token")
    )
    monkeypatch.setattr(settings, "GENERATION_PROVIDER", "mock")
    monkeypatch.setattr(settings, "AI_PROVIDER", "mock")
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(
        settings, "OIDC_ISSUER_URL", "https://sso.example.com/realms/agentforge"
    )
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", "agentforge-api")
    monkeypatch.setattr(settings, "OIDC_ALLOW_INSECURE_HTTP", False)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_SECRET", SecretStr("oidc-secret"))
    monkeypatch.setattr(settings, "BFF_SESSION_ENABLED", True)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", True)
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", False)
    monkeypatch.setattr(
        settings, "APP_PUBLIC_BASE_URL", "https://agentforge.example.com"
    )
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_FAIL_CLOSED", True)
    monkeypatch.setattr(settings, "SECRET_KEY", SecretStr("prod-session-secret-123456"))
    monkeypatch.setattr(settings, "RATE_LIMIT_TRUSTED_PROXIES", ["172.30.10.250/32"])
    monkeypatch.setattr(settings, "TLS_PROXY_INTERNAL_IP", "172.30.10.250")
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://agentforge.example.com"])

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, object]) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    calls: list[str] = []

    def _healthy_get(url: str, timeout: float = 3.0) -> _FakeResp:
        calls.append(url)
        return _FakeResp(200, {"status": "ok", "docker_available": True})

    def _forbid_cli(*args: object, **kwargs: object) -> bool:
        raise AssertionError("CLIDockerClient must not be used when broker is set")

    monkeypatch.setattr(
        "backend.app.execution.docker_runner.CLIDockerClient.is_available",
        _forbid_cli,
    )
    monkeypatch.setattr(httpx, "get", _healthy_get)

    ok_resp = client.get("/api/v1/ready")
    assert ok_resp.status_code == 200
    assert calls == ["http://execution-broker:8001/health"]
    ok_data = ok_resp.json()
    assert ok_data["ready"] is True
    assert ok_data["checks"]["docker_sandbox"]["status"] == "ok"
    assert ok_data["checks"]["docker_sandbox"]["details"]["mode"] == "broker"
    assert ok_data["checks"]["oidc"]["status"] == "ok"

    def _unhealthy_get(url: str, timeout: float = 3.0) -> _FakeResp:
        return _FakeResp(503, {"detail": "Docker daemon is not responsive"})

    monkeypatch.setattr(httpx, "get", _unhealthy_get)
    bad_resp = client.get("/api/v1/ready")
    assert bad_resp.status_code == 503
    bad_data = bad_resp.json()
    assert bad_data["ready"] is False
    assert bad_data["checks"]["docker_sandbox"]["status"] == "unavailable"
    assert bad_data["checks"]["docker_sandbox"]["details"]["mode"] == "broker"
