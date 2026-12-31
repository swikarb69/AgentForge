"""AgentForge FastAPI Foundation Entrypoint."""

import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.app.api.routes import (
    approval,
    auth,
    dashboard,
    debugging,
    execution,
    generation,
    issues,
    planning,
    repositories,
    review,
    workflows,
)
from backend.app.core.config import settings
from backend.app.core.logging_config import configure_logging
from backend.app.core.rate_limit import (
    ActorRateLimitMiddleware,
    IngressRateLimitMiddleware,
)
from backend.app.core.telemetry import (
    CorrelationIdMiddleware,
    MetricsResponse,
    ReadinessResponse,
    check_readiness,
    collect_metrics,
    format_prometheus_metrics,
    record_auth_failure,
    record_authz_denial,
)
from backend.app.orchestration.service import get_orchestration_service
from backend.app.orchestration.storage import InMemoryWorkflowStore

logger = logging.getLogger(__name__)

PUBLIC_EXEMPT_PATHS: set[str] = {
    "/api/v1/health",
    "/api/v1/version",
    "/api/v1/ready",
    "/api/v1/auth/login",
    "/api/v1/auth/callback",
    "/api/v1/auth/logout",
    "/api/v1/auth/session",
    "/docs",
    "/redoc",
    "/openapi.json",
}


def _is_public_path(path: str) -> bool:
    """Return True if path is exempt from API authentication."""
    normalized = path.rstrip("/")
    if normalized in ("/api/v1/metrics", "/api/v1/metrics/prometheus"):
        return not settings.is_production or settings.PUBLIC_METRICS_ENABLED
    if normalized in PUBLIC_EXEMPT_PATHS or path in PUBLIC_EXEMPT_PATHS:
        return True
    if path.startswith("/docs") or path.startswith("/redoc"):
        return True
    return False


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Enforce production security headers on all HTTP responses."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "0"
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
        response.headers["Content-Security-Policy"] = "default-src 'self'"
        return response


class RequestSizeLimitMiddleware:
    """Enforce bounded HTTP request body sizes for both Content-Length and chunked streams."""  # noqa: E501

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    async def _send_error(send: Send, status_code: int, detail: str) -> None:
        async def _empty_receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        resp = JSONResponse(status_code=status_code, content={"detail": detail})
        await resp({"type": "http", "http_version": "1.1"}, _empty_receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        max_bytes = settings.MAX_REQUEST_BODY_BYTES
        headers = scope.get("headers", ())
        content_lengths = [
            val.decode("latin-1").strip()
            for key, val in headers
            if key.lower() == b"content-length"
        ]
        transfer_encodings = [
            val.decode("latin-1").strip().lower()
            for key, val in headers
            if key.lower() == b"transfer-encoding"
        ]

        declared_len: int | None = None
        if content_lengths:
            if len(content_lengths) > 1 and len(set(content_lengths)) > 1:
                await self._send_error(
                    send,
                    status.HTTP_400_BAD_REQUEST,
                    "Conflicting Content-Length headers.",
                )
                return
            raw_cl = content_lengths[0]
            if not raw_cl.isascii() or not raw_cl.isdigit():
                await self._send_error(
                    send,
                    status.HTTP_400_BAD_REQUEST,
                    "Invalid Content-Length header.",
                )
                return
            declared_len = int(raw_cl)
            if declared_len > max_bytes:
                await self._send_error(
                    send,
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    "Request payload exceeds configured size limit.",
                )
                return

        method = str(scope.get("method", "GET")).upper()
        has_chunked = any("chunked" in te for te in transfer_encodings)
        should_precheck_stream = (
            has_chunked
            or declared_len is not None
            or method in ("POST", "PUT", "PATCH", "DELETE")
        )

        if should_precheck_stream:
            buffered: list[Message] = []
            received_bytes = 0
            while True:
                msg = await receive()
                buffered.append(msg)
                msg_type = msg.get("type")
                if msg_type == "http.disconnect":
                    # Transport already closed before request completion; abort cleanly
                    # without invoking handlers or sending invalid post-disconnect HTTP.
                    return
                if msg_type == "http.request":
                    chunk = msg.get("body", b"")
                    received_bytes += len(chunk)
                    if received_bytes > max_bytes:
                        await self._send_error(
                            send,
                            status.HTTP_413_CONTENT_TOO_LARGE,
                            "Request payload exceeds configured size limit.",
                        )
                        return
                    if not msg.get("more_body", False):
                        break

            idx = 0

            async def replay_receive() -> Message:
                nonlocal idx
                if idx < len(buffered):
                    ev = buffered[idx]
                    idx += 1
                    return ev
                return await receive()

            await self.app(scope, replay_receive, send)
            return

        # Even on bodyless GET/HEAD/OPTIONS, wrap receive defensively to block smuggling
        streamed_bytes = 0

        async def guarded_receive() -> Message:
            nonlocal streamed_bytes
            msg = await receive()
            if msg.get("type") == "http.request":
                streamed_bytes += len(msg.get("body", b""))
                if streamed_bytes > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail="Request payload exceeds configured size limit.",
                    )
            return msg

        response_started = False

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except HTTPException as exc:
            if not response_started:
                await self._send_error(send, exc.status_code, str(exc.detail))


def _extract_bearer_token(auth_header: str | None) -> str | None:
    """Extract a non-empty Bearer token using case-insensitive scheme matching."""
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


class APIKeyAuthMiddleware(BaseHTTPMiddleware):
    """Enforce API key authentication for protected endpoints when enabled."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if request.method == "OPTIONS":
            return await call_next(request)

        # IMMUTABLE PRODUCTION GUARD:
        # Authentication is ALWAYS enforced in production;
        # cannot be disabled via Compose or environment overrides.
        if not settings.is_auth_enforced:
            return await call_next(request)

        if _is_public_path(request.url.path):
            return await call_next(request)

        api_key_fallback_allowed = settings.API_KEY_AUTH_ENABLED or (
            settings.is_production and not settings.OIDC_ENABLED
        )

        # If Keycloak OIDC is active, allow authenticated OIDC Bearer JWT or
        # server-side BFF cookie sessions across protected routes in addition to
        # valid service API keys.
        if settings.OIDC_ENABLED:
            auth_header = request.headers.get("authorization", "")
            bearer_token = _extract_bearer_token(auth_header)
            session_cookie = request.cookies.get(settings.BFF_COOKIE_NAME)
            x_actor_hdr = request.headers.get("x-actor-token")
            if bearer_token is not None or session_cookie or x_actor_hdr is not None:
                try:
                    actor = await auth.resolve_authenticated_actor(
                        request,
                        authorization=auth_header or None,
                        x_actor_token=x_actor_hdr,
                        x_csrf_token=request.headers.get("x-csrf-token"),
                    )
                    request.state.oidc_actor = actor
                except HTTPException as http_exc:
                    if http_exc.status_code == status.HTTP_403_FORBIDDEN:
                        record_authz_denial()
                        return JSONResponse(
                            status_code=status.HTTP_403_FORBIDDEN,
                            content={"detail": str(http_exc.detail)},
                        )
                    record_auth_failure()
                    return JSONResponse(
                        status_code=http_exc.status_code,
                        content={"detail": str(http_exc.detail)},
                    )
                except Exception:
                    # Reject invalid OIDC credentials cleanly unless an enabled
                    # service X-API-Key was explicitly provided alongside
                    api_key_hdr = request.headers.get("x-api-key")
                    configured_key = (
                        settings.API_KEY.get_secret_value()
                        if settings.API_KEY
                        else None
                    )
                    if (
                        not api_key_fallback_allowed
                        or not api_key_hdr
                        or not configured_key
                        or not hmac.compare_digest(api_key_hdr, configured_key)
                    ):
                        record_auth_failure()
                        logger.warning(
                            "Authentication failed for OIDC/BFF request (path=%s).",
                            request.url.path,
                        )
                        return JSONResponse(
                            status_code=401,
                            content={
                                "detail": (
                                    "Invalid or missing authentication credentials"
                                )
                            },
                            headers={"WWW-Authenticate": "Bearer"},
                        )
                    logger.info(
                        "Authenticated static API-key fallback request (path=%s).",
                        request.url.path,
                    )
                    request.state.api_key_authenticated = True
                    return await call_next(request)
                else:
                    return await call_next(request)

        if not api_key_fallback_allowed:
            record_auth_failure()
            logger.warning(
                "Rejected unauthenticated request (API key disabled, path=%s).",
                request.url.path,
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing authentication credentials"},
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Extract API key from header: X-API-Key or Authorization Bearer
        api_key = request.headers.get("x-api-key")
        if not api_key:
            api_key = _extract_bearer_token(request.headers.get("authorization", ""))

        configured_key = (
            settings.API_KEY.get_secret_value() if settings.API_KEY else None
        )

        if (
            not api_key
            or not configured_key
            or not hmac.compare_digest(api_key, configured_key)
        ):
            record_auth_failure()
            logger.warning(
                "Rejected invalid or missing API key (path=%s).",
                request.url.path,
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing API key"},
            )

        logger.info("Authenticated static API-key request (path=%s).", request.url.path)
        request.state.api_key_authenticated = True
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Execute startup configuration validation and shutdown lifecycle tasks."""
    configure_logging(level=settings.LOG_LEVEL, log_format=settings.LOG_FORMAT)
    generation.generation_service.ensure_open()
    debugging.debugging_service.ensure_open()

    errors = settings.validate_configuration()
    if errors:
        msg = f"Configuration validation failed: {'; '.join(errors)}"
        if settings.is_production:
            logger.critical(msg)
            raise RuntimeError(msg)
        logger.warning(msg)

    orch_provider = app.dependency_overrides.get(
        get_orchestration_service, get_orchestration_service
    )
    orch_service = orch_provider()
    if not isinstance(orch_service.store, InMemoryWorkflowStore):
        reconciled = await orch_service.reconcile_interrupted_workflows()
        if reconciled:
            logger.warning(
                "Startup reconciliation processed %d interrupted workflow(s): %s",
                len(reconciled),
                reconciled,
            )

    logger.info(
        "AgentForge %s starting up in %s environment.",
        settings.APP_VERSION,
        settings.ENVIRONMENT,
    )
    try:
        yield
    finally:
        await generation.generation_service.aclose()
        await debugging.debugging_service.aclose()
        logger.info("AgentForge shutting down.")


class HealthResponse(BaseModel):
    """Schema for API health status check."""

    status: str = Field(
        default="healthy", description="Current operational status of the service"
    )


class VersionResponse(BaseModel):
    """Schema for API version details."""

    name: str = Field(description="Name of the application")
    version: str = Field(description="Version string of the application")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description=(
        "AgentForge: Autonomous AI software-engineering agent transforming "
        "GitHub issues into tested, reviewed, and auditable pull requests."
    ),
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
    lifespan=lifespan,
)

# Register Middlewares (added in order: inner -> outer)
app.add_middleware(ActorRateLimitMiddleware)
app.add_middleware(APIKeyAuthMiddleware)
app.add_middleware(IngressRateLimitMiddleware)
app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(CorrelationIdMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials="*" not in settings.CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register API routers
app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(repositories.router)
app.include_router(issues.router)
app.include_router(planning.router)
app.include_router(generation.router)
app.include_router(execution.router)
app.include_router(debugging.router)
app.include_router(review.router)
app.include_router(approval.router)
app.include_router(workflows.router)


@app.get(
    "/api/v1/health",
    response_model=HealthResponse,
    summary="Health Check",
    tags=["System"],
)
def get_health() -> HealthResponse:
    """Return health status of the AgentForge application."""
    return HealthResponse(status="healthy")


@app.get(
    "/api/v1/version",
    response_model=VersionResponse,
    summary="Version Information",
    tags=["System"],
)
def get_version() -> VersionResponse:
    """Return application name and version details."""
    return VersionResponse(name=settings.APP_NAME, version=settings.APP_VERSION)


@app.get(
    "/api/v1/ready",
    response_model=ReadinessResponse,
    summary="Readiness Probe",
    tags=["System"],
)
async def get_readiness(response: Response) -> ReadinessResponse:
    """Return component readiness check results."""
    ready, checks = await check_readiness()
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        ready=ready,
        timestamp=datetime.now(UTC).isoformat(),
        environment=settings.ENVIRONMENT,
        checks=checks,
    )


@app.get(
    "/api/v1/metrics",
    response_model=MetricsResponse,
    summary="Operational Metrics",
    tags=["System"],
)
async def get_metrics() -> MetricsResponse:
    """Return runtime operational metrics."""
    return await collect_metrics()


@app.get(
    "/api/v1/metrics/prometheus",
    summary="Prometheus Text Metrics",
    tags=["System"],
)
async def get_prometheus_metrics() -> Response:
    """Return runtime metrics formatted for Prometheus scraping."""
    metrics = await collect_metrics()
    return Response(
        content=format_prometheus_metrics(metrics),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
