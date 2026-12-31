"""Production telemetry, readiness probes, and request tracing."""

import contextvars
import os
import platform
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

correlation_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)

APP_START_TIME: float = time.time()

_COUNTER_LOCK = threading.Lock()
_OPERATIONAL_COUNTERS: dict[str, int] = {
    "auth_failures": 0,
    "authz_denials": 0,
    "generation_successes": 0,
    "generation_failures": 0,
    "broker_failures": 0,
    "rate_limit_rejections": 0,
}


def record_auth_failure() -> None:
    """Increment atomic counter for failed authentication attempts."""
    with _COUNTER_LOCK:
        _OPERATIONAL_COUNTERS["auth_failures"] += 1


def record_authz_denial() -> None:
    """Increment atomic counter for denied authorization checks."""
    with _COUNTER_LOCK:
        _OPERATIONAL_COUNTERS["authz_denials"] += 1


def record_generation_outcome(*, success: bool) -> None:
    """Increment atomic counter for code generation success or failure."""
    key = "generation_successes" if success else "generation_failures"
    with _COUNTER_LOCK:
        _OPERATIONAL_COUNTERS[key] += 1


def record_broker_failure() -> None:
    """Increment atomic counter for sandbox execution broker failures."""
    with _COUNTER_LOCK:
        _OPERATIONAL_COUNTERS["broker_failures"] += 1


def record_rate_limit_rejection() -> None:
    """Increment atomic counter for HTTP rate-limit or limiter fail-closed denials."""
    with _COUNTER_LOCK:
        _OPERATIONAL_COUNTERS["rate_limit_rejections"] += 1


def reset_operational_counters() -> None:
    """Reset in-memory operational counters (intended for unit tests)."""
    with _COUNTER_LOCK:
        for key in _OPERATIONAL_COUNTERS:
            _OPERATIONAL_COUNTERS[key] = 0


def get_correlation_id() -> str | None:
    """Return current request correlation ID if available."""
    return correlation_id_ctx.get()


def get_uptime_seconds() -> float:
    """Return elapsed process uptime in seconds."""
    return round(time.time() - APP_START_TIME, 2)


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Track and propagate correlation IDs across incoming requests."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        correlation_id = (
            request.headers.get("x-correlation-id")
            or request.headers.get("x-request-id")
            or str(uuid.uuid4())
        )
        token = correlation_id_ctx.set(correlation_id)
        try:
            response = await call_next(request)
            response.headers["X-Correlation-ID"] = correlation_id
            response.headers["X-Request-ID"] = correlation_id
            return response
        finally:
            correlation_id_ctx.reset(token)


class ComponentCheck(BaseModel):
    """Health check outcome for an individual subsystem component."""

    status: str = Field(description="Operational status: ok, degraded, unavailable")
    message: str = Field(description="Descriptive status message")
    details: dict[str, Any] = Field(default_factory=dict)


class ReadinessResponse(BaseModel):
    """Readiness probe response payload."""

    ready: bool = Field(description="True if system is ready to accept traffic")
    timestamp: str = Field(description="ISO 8601 timestamp of check")
    environment: str = Field(description="Current application environment")
    checks: dict[str, ComponentCheck] = Field(
        description="Individual subsystem health and readiness checks"
    )


class WorkflowMetrics(BaseModel):
    """Live workflow execution metrics and counters."""

    total_workflows: int = Field(default=0)
    active_workflows: int = Field(default=0)
    completed_workflows: int = Field(default=0)
    failed_workflows: int = Field(default=0)
    paused_workflows: int = Field(default=0)
    failure_rate_percentage: float = Field(default=0.0)


class SystemMetrics(BaseModel):
    """Host environment and runtime process metrics."""

    uptime_seconds: float = Field(description="Application uptime in seconds")
    python_version: str = Field(description="Python runtime version")
    process_id: int = Field(description="Current process PID")
    platform: str = Field(description="Operating system platform")


class OperationalMetrics(BaseModel):
    """Non-sensitive security and operational event counters."""

    auth_failures: int = Field(default=0)
    authz_denials: int = Field(default=0)
    generation_successes: int = Field(default=0)
    generation_failures: int = Field(default=0)
    broker_failures: int = Field(default=0)
    rate_limit_rejections: int = Field(default=0)


class MetricsResponse(BaseModel):
    """System operational metrics response."""

    timestamp: str = Field(description="ISO 8601 timestamp of metrics snapshot")
    workflows: WorkflowMetrics = Field(description="Workflow execution statistics")
    system: SystemMetrics = Field(description="Host and runtime process metrics")
    operations: OperationalMetrics = Field(
        default_factory=OperationalMetrics,
        description="Security and provider outcome counters",
    )


async def check_readiness() -> tuple[bool, dict[str, ComponentCheck]]:
    """Check readiness across storage, sandbox/broker, OIDC, and configuration."""
    from backend.app.core.config import settings
    from backend.app.execution.docker_runner import BrokerDockerClient, CLIDockerClient
    from backend.app.orchestration.storage import create_workflow_store

    checks: dict[str, ComponentCheck] = {}
    overall_ready = True

    # 1. Check storage reachability
    try:
        store = create_workflow_store()
        await store.count()
        checks["storage"] = ComponentCheck(
            status="ok",
            message=f"Storage backend '{settings.STORAGE_BACKEND}' is reachable.",
            details={"backend": settings.STORAGE_BACKEND},
        )
    except Exception as err:
        overall_ready = False
        checks["storage"] = ComponentCheck(
            status="error",
            message=f"Storage check failed: {err}",
            details={"backend": settings.STORAGE_BACKEND, "error": str(err)},
        )

    # 2. Check execution broker (preferred) or local Docker sandbox reachability
    try:
        if settings.EXECUTION_BROKER_URL:
            broker_client = BrokerDockerClient(broker_url=settings.EXECUTION_BROKER_URL)
            docker_ok = broker_client.is_available()
            sandbox_mode = "broker"
            ok_msg = "Execution broker is reachable and healthy."
            fail_msg = "Execution broker unreachable or unhealthy."
        else:
            docker_client = CLIDockerClient()
            docker_ok = docker_client.is_available()
            sandbox_mode = "cli"
            ok_msg = "Docker sandbox is available."
            fail_msg = "Docker daemon unreachable or not installed."

        checks["docker_sandbox"] = ComponentCheck(
            status="ok" if docker_ok else "unavailable",
            message=ok_msg if docker_ok else fail_msg,
            details={
                "available": docker_ok,
                "mode": sandbox_mode,
                "fallback_allowed": settings.HOST_EXECUTION_FALLBACK_ALLOWED,
            },
        )
        if not docker_ok:
            record_broker_failure()
        if settings.is_production and not docker_ok:
            overall_ready = False
    except Exception as err:
        record_broker_failure()
        checks["docker_sandbox"] = ComponentCheck(
            status="unavailable",
            message=f"Docker check error: {err}",
            details={"error": str(err)},
        )
        if settings.is_production:
            overall_ready = False

    # 3. Check configuration safety constraints
    config_errors = settings.validate_configuration()
    if config_errors:
        overall_ready = False
        checks["configuration"] = ComponentCheck(
            status="error",
            message="Configuration validation errors detected.",
            details={"errors": config_errors},
        )
    else:
        checks["configuration"] = ComponentCheck(
            status="ok",
            message="Configuration safety rules verified.",
            details={"environment": settings.ENVIRONMENT},
        )

    # 4. Check OIDC configuration readiness when enabled
    if settings.OIDC_ENABLED:
        oidc_ok = settings.is_oidc_configured
        checks["oidc"] = ComponentCheck(
            status="ok" if oidc_ok else "error",
            message=(
                "OIDC provider configuration loaded."
                if oidc_ok
                else "OIDC enabled without required issuer/audience configuration."
            ),
            details={"provider": settings.OIDC_PROVIDER_NAME},
        )
        if not oidc_ok:
            overall_ready = False

    return overall_ready, checks


async def collect_metrics() -> MetricsResponse:
    """Gather live workflow execution counters and host runtime metrics."""
    from backend.app.orchestration.states import WorkflowStatus
    from backend.app.orchestration.storage import create_workflow_store

    store = create_workflow_store()
    try:
        total = await store.count()
        running = await store.count(WorkflowStatus.RUNNING)
        queued = await store.count(WorkflowStatus.QUEUED)
        retrying = await store.count(WorkflowStatus.RETRYING)
        waiting = await store.count(WorkflowStatus.WAITING_FOR_APPROVAL)
        active = running + queued + retrying + waiting
        completed = await store.count(WorkflowStatus.COMPLETED)
        failed = await store.count(WorkflowStatus.FAILED)
        paused = await store.count(WorkflowStatus.PAUSED)
        rate = round((failed / total * 100.0), 2) if total > 0 else 0.0
    except Exception:
        total = 0
        active = 0
        completed = 0
        failed = 0
        paused = 0
        rate = 0.0

    wf_metrics = WorkflowMetrics(
        total_workflows=total,
        active_workflows=active,
        completed_workflows=completed,
        failed_workflows=failed,
        paused_workflows=paused,
        failure_rate_percentage=rate,
    )

    sys_metrics = SystemMetrics(
        uptime_seconds=get_uptime_seconds(),
        python_version=platform.python_version(),
        process_id=os.getpid(),
        platform=platform.platform(),
    )

    with _COUNTER_LOCK:
        ops_snapshot = OperationalMetrics(**_OPERATIONAL_COUNTERS)

    return MetricsResponse(
        timestamp=datetime.now(UTC).isoformat(),
        workflows=wf_metrics,
        system=sys_metrics,
        operations=ops_snapshot,
    )


def format_prometheus_metrics(metrics: MetricsResponse) -> str:
    """Render non-sensitive MetricsResponse counters in Prometheus text format."""
    wf = metrics.workflows
    ops = metrics.operations
    lines = [
        "# HELP agentforge_uptime_seconds Application uptime in seconds.",
        "# TYPE agentforge_uptime_seconds gauge",
        f"agentforge_uptime_seconds {metrics.system.uptime_seconds}",
        "# HELP agentforge_workflows_total Total workflow runs stored.",
        "# TYPE agentforge_workflows_total gauge",
        f"agentforge_workflows_total {wf.total_workflows}",
        "# HELP agentforge_workflows_active Currently active workflow runs.",
        "# TYPE agentforge_workflows_active gauge",
        f"agentforge_workflows_active {wf.active_workflows}",
        "# HELP agentforge_workflows_completed Completed workflow runs.",
        "# TYPE agentforge_workflows_completed gauge",
        f"agentforge_workflows_completed {wf.completed_workflows}",
        "# HELP agentforge_workflows_failed Failed workflow runs.",
        "# TYPE agentforge_workflows_failed gauge",
        f"agentforge_workflows_failed {wf.failed_workflows}",
        "# HELP agentforge_workflows_paused Paused workflow runs.",
        "# TYPE agentforge_workflows_paused gauge",
        f"agentforge_workflows_paused {wf.paused_workflows}",
        "# HELP agentforge_workflow_failure_rate_percentage "
        "Workflow failure percentage.",
        "# TYPE agentforge_workflow_failure_rate_percentage gauge",
        f"agentforge_workflow_failure_rate_percentage {wf.failure_rate_percentage}",
        "# HELP agentforge_auth_failures_total Failed authentication attempts.",
        "# TYPE agentforge_auth_failures_total counter",
        f"agentforge_auth_failures_total {ops.auth_failures}",
        "# HELP agentforge_authz_denials_total Denied authorization checks.",
        "# TYPE agentforge_authz_denials_total counter",
        f"agentforge_authz_denials_total {ops.authz_denials}",
        "# HELP agentforge_generation_successes_total Successful code generations.",
        "# TYPE agentforge_generation_successes_total counter",
        f"agentforge_generation_successes_total {ops.generation_successes}",
        "# HELP agentforge_generation_failures_total Failed code generations.",
        "# TYPE agentforge_generation_failures_total counter",
        f"agentforge_generation_failures_total {ops.generation_failures}",
        "# HELP agentforge_broker_failures_total Execution broker failures.",
        "# TYPE agentforge_broker_failures_total counter",
        f"agentforge_broker_failures_total {ops.broker_failures}",
        "# HELP agentforge_rate_limit_rejections_total HTTP rate-limit rejections.",
        "# TYPE agentforge_rate_limit_rejections_total counter",
        f"agentforge_rate_limit_rejections_total {ops.rate_limit_rejections}",
    ]
    return "\n".join(lines) + "\n"
