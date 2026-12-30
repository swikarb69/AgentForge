"""Production HTTP rate limiting with SQLite WAL backing and anti-spoofing identity."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import posixpath
import re
import sqlite3
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.app.approval.artifact_vault import resolve_vault_db_path
from backend.app.core.config import settings
from backend.app.core.telemetry import record_rate_limit_rejection

logger = logging.getLogger(__name__)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_EXEMPT_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/healthz",
        "/api/v1/health",
        "/api/v1/ready",
        "/api/v1/version",
    }
)

_AUTH_LOGIN_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/callback",
    }
)

_EXPENSIVE_POST_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/generation/create",
        "/api/v1/debugging/repair",
        "/api/v1/execution/create",
        "/api/v1/planning/create",
        "/api/v1/reviews/create",
        "/api/v1/reviews",
        "/api/v1/issues/analyze",
        "/api/v1/issues/context",
        "/api/v1/repositories/analyze",
        "/api/v1/repositories/search",
        "/api/v1/workflows",
    }
)

_WORKFLOW_LIFECYCLE_RE = re.compile(r"^/api/v1/workflows/[^/]+/(pause|resume|cancel)$")
_APPROVAL_ACTION_RE = re.compile(
    r"^/api/v1/approval/requests/[^/]+/(decide|revoke|release)$"
)


class RateLimitBackendError(RuntimeError):
    """Raised when the rate-limit persistence backend cannot serve a check."""


@dataclass(frozen=True)
class RateLimitPolicy:
    """Rate-limit policy definition for an HTTP endpoint category."""

    name: str
    max_requests: int
    window_seconds: int
    identity_mode: str  # "ip_only" | "actor_or_ip"
    fail_closed: bool = True


@dataclass(frozen=True)
class RateLimitDecision:
    """Atomic check-and-increment outcome for a single request."""

    allowed: bool
    policy_name: str
    limit: int
    remaining: int
    reset_at: int
    retry_after: int


def normalize_rate_limit_path(raw_path: str) -> str:
    """Normalize HTTP path to prevent slash/case/dot-segment policy bypass."""
    text = (raw_path or "/").strip().lower()
    if not text.startswith("/"):
        text = "/" + text
    collapsed = re.sub(r"/+", "/", text)
    normalized = posixpath.normpath(collapsed)
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    if normalized != "/":
        normalized = normalized.rstrip("/")
    return normalized


def parse_trusted_proxy_networks(cidrs: Sequence[str]) -> tuple[IPNetwork, ...]:
    """Parse configured trusted proxy IPs/CIDRs into normalized IP network objects."""
    networks: list[IPNetwork] = []
    for raw in cidrs:
        cleaned = str(raw).strip()
        if not cleaned:
            continue
        net = ipaddress.ip_network(cleaned, strict=False)
        if (
            isinstance(net, ipaddress.IPv6Network)
            and net.network_address.ipv4_mapped is not None
            and net.prefixlen >= 96
        ):
            mapped_prefix = net.prefixlen - 96
            net = ipaddress.ip_network(
                f"{net.network_address.ipv4_mapped}/{mapped_prefix}",
                strict=False,
            )
        networks.append(net)
    return tuple(networks)


def _normalize_ip_address(
    raw: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse IP address and unwrap IPv4-mapped IPv6 addresses consistently."""
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_trusted_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    trusted_networks: tuple[IPNetwork, ...],
) -> bool:
    return any(addr in net for net in trusted_networks)


def extract_client_ip(
    scope: Scope,
    trusted_networks: tuple[IPNetwork, ...],
) -> str:
    """Resolve client IP safely without trusting spoofed headers from untrusted peers.

    Walks ``X-Forwarded-For`` from right to left only when the immediate TCP peer
    belongs to ``trusted_networks``, stopping at the first untrusted address.
    Normalizes IPv4-mapped IPv6 addresses (``::ffff:a.b.c.d`` -> ``a.b.c.d``)
    before CIDR matching and key emission.
    """
    client = scope.get("client")
    peer_raw = str(client[0]).strip() if client and client[0] else ""
    peer_addr = _normalize_ip_address(peer_raw)
    if peer_addr is None:
        return "unknown"

    if not trusted_networks or not _is_trusted_ip(peer_addr, trusted_networks):
        return str(peer_addr)

    headers = Headers(scope=scope)
    xff_values = headers.getlist("x-forwarded-for")
    chain: list[str] = []
    for val in xff_values:
        for part in val.split(","):
            candidate = part.strip()
            if candidate:
                chain.append(candidate)

    for candidate in reversed(chain):
        addr = _normalize_ip_address(candidate)
        if addr is None:
            # Malformed untrusted spoof token cannot fragment rate-limit keys.
            return str(peer_addr)
        if not _is_trusted_ip(addr, trusted_networks):
            return str(addr)

    x_real_ip = headers.get("x-real-ip", "").strip()
    if x_real_ip:
        real_addr = _normalize_ip_address(x_real_ip)
        if real_addr is None:
            return str(peer_addr)
        if not _is_trusted_ip(real_addr, trusted_networks):
            return str(real_addr)

    return str(peer_addr)


def is_exempt_request(method: str, raw_path: str) -> bool:
    """Return True for CORS preflight and health/liveness/readiness probes."""
    if method.upper() == "OPTIONS":
        return True
    norm = normalize_rate_limit_path(raw_path)
    return norm in _EXEMPT_EXACT_PATHS


def classify_ingress_policy(method: str, raw_path: str) -> RateLimitPolicy | None:
    """Return pre-auth IP rate-limit policy or None if request is exempt."""
    if is_exempt_request(method, raw_path):
        return None
    norm = normalize_rate_limit_path(raw_path)
    window = max(1, int(settings.RATE_LIMIT_WINDOW_SECONDS))
    if norm in _AUTH_LOGIN_PATHS:
        return RateLimitPolicy(
            name="auth_login",
            max_requests=max(1, int(settings.RATE_LIMIT_AUTH_LOGIN_MAX)),
            window_seconds=window,
            identity_mode="ip_only",
            fail_closed=True,
        )
    if norm.startswith("/api/") or norm in ("/docs", "/redoc", "/openapi.json"):
        return RateLimitPolicy(
            name="ip_ingress",
            max_requests=max(1, int(settings.RATE_LIMIT_IP_MAX)),
            window_seconds=window,
            identity_mode="ip_only",
            fail_closed=bool(settings.is_production or settings.RATE_LIMIT_FAIL_CLOSED),
        )
    return None


def classify_actor_policy(method: str, raw_path: str) -> RateLimitPolicy | None:
    """Return route-category policy keyed by verified actor (fallback client IP)."""
    if is_exempt_request(method, raw_path):
        return None
    norm = normalize_rate_limit_path(raw_path)
    upper_method = method.upper()
    window = max(1, int(settings.RATE_LIMIT_WINDOW_SECONDS))
    fail_closed_cfg = bool(settings.is_production or settings.RATE_LIMIT_FAIL_CLOSED)

    # Auth login/callback already enforced strictly at pre-auth ingress layer.
    if norm in _AUTH_LOGIN_PATHS:
        return None

    if norm.startswith("/api/v1/auth/") or norm == "/api/v1/auth":
        return RateLimitPolicy(
            name="auth_session",
            max_requests=max(1, int(settings.RATE_LIMIT_AUTH_SESSION_MAX)),
            window_seconds=window,
            identity_mode="actor_or_ip",
            fail_closed=True,
        )

    if upper_method == "POST" and norm in _EXPENSIVE_POST_PATHS:
        return RateLimitPolicy(
            name="ai_expensive",
            max_requests=max(1, int(settings.RATE_LIMIT_EXPENSIVE_MAX)),
            window_seconds=window,
            identity_mode="actor_or_ip",
            fail_closed=fail_closed_cfg,
        )

    if upper_method == "POST" and (
        norm == "/api/v1/approval/requests"
        or _WORKFLOW_LIFECYCLE_RE.fullmatch(norm) is not None
        or _APPROVAL_ACTION_RE.fullmatch(norm) is not None
    ):
        return RateLimitPolicy(
            name="governance_write",
            max_requests=max(1, int(settings.RATE_LIMIT_WRITE_MAX)),
            window_seconds=window,
            identity_mode="actor_or_ip",
            fail_closed=fail_closed_cfg,
        )

    if norm.startswith("/api/") or norm in ("/docs", "/redoc", "/openapi.json"):
        return RateLimitPolicy(
            name="api_read",
            max_requests=max(1, int(settings.RATE_LIMIT_DEFAULT_MAX)),
            window_seconds=window,
            identity_mode="actor_or_ip",
            fail_closed=fail_closed_cfg,
        )
    return None


def _current_timestamp() -> float:
    """Return current Unix epoch seconds (isolated seam for deterministic tests)."""
    return time.time()


def _hash_subject(scope_label: str, raw_subject: str) -> str:
    """Hash rate-limit subjects to avoid storing raw IPs or actor tokens plainly."""
    payload = f"{scope_label}:{raw_subject}".encode()
    return hashlib.sha256(payload).hexdigest()


def _resolve_rate_limit_db_target(explicit_path: str | Path | None) -> str:
    if explicit_path is not None:
        return resolve_vault_db_path(explicit_path)
    cfg_path = (settings.RATE_LIMIT_DB_PATH or "").strip()
    if cfg_path:
        return resolve_vault_db_path(cfg_path)
    if settings.is_production or settings.STORAGE_BACKEND.lower() == "sqlite":
        return resolve_vault_db_path(None)
    return ":memory:"


class SqliteRateLimitStore:
    """Atomic SQLite WAL rate-limit counter store shared across threads/workers."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._db_target = _resolve_rate_limit_db_target(db_path)
        self._is_memory = self._db_target == ":memory:"
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = None
        self._write_ops = 0

        if self._is_memory:
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._init_schema(self._mem_conn)
        else:
            path_obj = Path(self._db_target)
            path_obj.parent.mkdir(parents=True, exist_ok=True)
            self._init_file_store()
            if os.name == "posix" and path_obj.exists():
                os.chmod(path_obj, 0o600)

    def _init_file_store(self) -> None:
        """Enable WAL mode and initialize schema safely under concurrent cold start."""
        for attempt in range(8):
            conn = self._connect()
            try:
                mode_row = conn.execute("PRAGMA journal_mode").fetchone()
                if mode_row is None or str(mode_row[0]).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                self._init_schema(conn)
                return
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 7:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
            finally:
                conn.close()

    @property
    def db_target(self) -> str:
        """Return resolved SQLite target path (or ``:memory:``)."""
        return self._db_target

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                raise RateLimitBackendError(
                    "In-memory rate-limit store is not initialized."
                )
            return self._mem_conn
        conn = sqlite3.connect(
            self._db_target,
            timeout=30.0,
            isolation_level=None,
        )
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rate_limit_counters (
                    policy_name TEXT NOT NULL,
                    subject_hash TEXT NOT NULL,
                    window_start INTEGER NOT NULL,
                    request_count INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    PRIMARY KEY (policy_name, subject_hash, window_start)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_rate_limit_expires
                ON rate_limit_counters (expires_at)
                """
            )

    def check_and_increment(
        self,
        policy: RateLimitPolicy,
        *,
        subject_key: str,
        now: float | None = None,
    ) -> RateLimitDecision:
        """Atomically increment fixed-window counter and evaluate limit."""
        ts = _current_timestamp() if now is None else float(now)
        window = max(1, policy.window_seconds)
        window_start = (int(ts) // window) * window
        reset_at = window_start + window
        retry_after = max(1, reset_at - int(ts))
        subject_hash = _hash_subject(policy.name, subject_key)
        expires_at = reset_at + window

        try:
            if self._is_memory:
                with self._lock:
                    conn = self._connect()
                    count = self._atomic_increment(
                        conn,
                        policy_name=policy.name,
                        subject_hash=subject_hash,
                        window_start=window_start,
                        expires_at=expires_at,
                        now_int=int(ts),
                    )
            else:
                conn = self._connect()
                try:
                    with self._lock:
                        count = self._atomic_increment(
                            conn,
                            policy_name=policy.name,
                            subject_hash=subject_hash,
                            window_start=window_start,
                            expires_at=expires_at,
                            now_int=int(ts),
                        )
                finally:
                    conn.close()
        except sqlite3.Error as err:
            raise RateLimitBackendError(
                "Rate-limit database operation failed."
            ) from err

        allowed = count <= policy.max_requests
        remaining = max(0, policy.max_requests - count)
        return RateLimitDecision(
            allowed=allowed,
            policy_name=policy.name,
            limit=policy.max_requests,
            remaining=remaining,
            reset_at=reset_at,
            retry_after=retry_after,
        )

    def _atomic_increment(
        self,
        conn: sqlite3.Connection,
        *,
        policy_name: str,
        subject_hash: str,
        window_start: int,
        expires_at: int,
        now_int: int,
    ) -> int:
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._write_ops += 1
            if self._write_ops % 64 == 0:
                conn.execute(
                    "DELETE FROM rate_limit_counters WHERE expires_at <= ?",
                    (now_int,),
                )
            conn.execute(
                """
                INSERT INTO rate_limit_counters (
                    policy_name, subject_hash, window_start, request_count, expires_at
                )
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(policy_name, subject_hash, window_start)
                DO UPDATE SET
                    request_count = rate_limit_counters.request_count + 1,
                    expires_at = excluded.expires_at
                """,
                (policy_name, subject_hash, window_start, expires_at),
            )
            row = conn.execute(
                """
                SELECT request_count FROM rate_limit_counters
                WHERE policy_name = ? AND subject_hash = ? AND window_start = ?
                """,
                (policy_name, subject_hash, window_start),
            ).fetchone()
            conn.commit()
            return int(row[0]) if row is not None else 1
        except Exception:
            conn.rollback()
            raise

    def reset(self) -> None:
        """Clear all stored rate-limit counters (intended for isolated tests)."""
        if self._is_memory:
            with self._lock:
                self._connect().execute("DELETE FROM rate_limit_counters")
                return
        conn = self._connect()
        try:
            with self._lock:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM rate_limit_counters")
                conn.commit()
        finally:
            conn.close()


_STORE_LOCK = threading.Lock()
_CACHED_TARGET: str | None = None
_CACHED_STORE: SqliteRateLimitStore | None = None


def get_rate_limit_store(
    explicit_path: str | Path | None = None,
) -> SqliteRateLimitStore:
    """Return process rate-limit store matching current DB target settings."""
    global _CACHED_TARGET, _CACHED_STORE
    desired = _resolve_rate_limit_db_target(explicit_path)
    with _STORE_LOCK:
        if _CACHED_STORE is None or _CACHED_TARGET != desired:
            _CACHED_STORE = SqliteRateLimitStore(db_path=desired)
            _CACHED_TARGET = _CACHED_STORE.db_target
        return _CACHED_STORE


def reset_rate_limit_store() -> None:
    """Clear cached rate-limit counters cleanly during test teardown."""
    with _STORE_LOCK:
        if _CACHED_STORE is not None:
            _CACHED_STORE.reset()


def _resolve_verified_actor_subject(scope: Scope, client_ip: str) -> str:
    """Derive tamper-resistant subject key for actor-scoped policies."""
    state = scope.get("state")
    if isinstance(state, dict):
        oidc_actor = state.get("oidc_actor")
        if oidc_actor is not None and getattr(oidc_actor, "actor_id", None):
            return f"actor:{oidc_actor.actor_id}"
        if state.get("api_key_authenticated"):
            return f"service:api_key:{client_ip}"

    # When local development/test mode uses X-Actor-Token without OIDC_ENABLED,
    # validate against LocalTestIdentityProvider rather than trusting arbitrary IDs.
    headers = Headers(scope=scope)
    if settings.OIDC_ENABLED and settings.BFF_SESSION_ENABLED:
        raw_cookies = headers.get("cookie", "")
        cookie_prefix = f"{settings.BFF_COOKIE_NAME}="
        session_cookie = ""
        for part in raw_cookies.split(";"):
            trimmed = part.strip()
            if trimmed.startswith(cookie_prefix):
                session_cookie = trimmed[len(cookie_prefix) :].strip()
                break
        if session_cookie:
            try:
                from backend.app.api.routes import approval as approval_routes

                id_store = approval_routes.approval_service.identity_store
                session = id_store.get_bff_session(session_cookie)
                if session is not None and session.actor_id:
                    return f"actor:{session.actor_id}"
            except Exception:
                logger.debug("BFF session rate-limit lookup skipped.", exc_info=True)

    if not settings.is_production and not settings.OIDC_ENABLED:
        x_actor = headers.get("x-actor-token", "").strip()
        bearer = ""
        raw_auth = headers.get("authorization", "").strip()
        if raw_auth:
            parts = raw_auth.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                bearer = parts[1].strip()
        candidate = ""
        if bearer and x_actor:
            if bearer == x_actor:
                candidate = bearer
        elif bearer or x_actor:
            candidate = bearer or x_actor
        if candidate:
            try:
                from backend.app.api.routes import approval as approval_routes
                from backend.app.approval.identity import LocalTestIdentityProvider

                provider = approval_routes.approval_service.identity_provider
                if isinstance(provider, LocalTestIdentityProvider):
                    mapped_actor_id = provider._tokens.get(candidate)
                    if mapped_actor_id:
                        return f"actor:{mapped_actor_id}"
            except Exception:
                logger.debug("Local actor rate-limit lookup skipped.", exc_info=True)

    return f"ip:{client_ip}"


def _rate_limit_headers(decision: RateLimitDecision) -> list[tuple[bytes, bytes]]:
    return [
        (b"x-ratelimit-limit", str(decision.limit).encode("ascii")),
        (b"x-ratelimit-remaining", str(decision.remaining).encode("ascii")),
        (b"x-ratelimit-reset", str(decision.reset_at).encode("ascii")),
    ]


async def _send_json_error(
    send: Send,
    status_code: int,
    detail: str,
    headers: dict[str, str],
) -> None:
    async def _empty_receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    resp = JSONResponse(
        status_code=status_code,
        content={"detail": detail},
        headers=headers,
    )
    await resp({"type": "http", "http_version": "1.1"}, _empty_receive, send)


async def _evaluate_middleware_policy(
    app: ASGIApp,
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    policy: RateLimitPolicy | None,
    subject_key: str,
    store: SqliteRateLimitStore | None,
) -> None:
    if policy is None or not settings.RATE_LIMIT_ENABLED:
        await app(scope, receive, send)
        return

    active_store = store if store is not None else get_rate_limit_store()
    try:
        decision = active_store.check_and_increment(policy, subject_key=subject_key)
    except Exception:
        logger.warning(
            "Rate-limit backend unavailable (policy=%s, fail_closed=%s).",
            policy.name,
            policy.fail_closed,
        )
        if (
            policy.fail_closed
            or settings.is_production
            or settings.RATE_LIMIT_FAIL_CLOSED
        ):
            record_rate_limit_rejection()
            await _send_json_error(
                send,
                503,
                "Rate limit service temporarily unavailable. Please retry shortly.",
                {"Retry-After": "5"},
            )
            return
        await app(scope, receive, send)
        return

    if not decision.allowed:
        record_rate_limit_rejection()
        logger.warning(
            "HTTP rate limit exceeded (policy=%s, window=%ds).",
            policy.name,
            policy.window_seconds,
        )
        await _send_json_error(
            send,
            429,
            "Too many requests. Please retry after the cooldown period.",
            {
                "Retry-After": str(decision.retry_after),
                "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(decision.reset_at),
            },
        )
        return

    extra_headers = _rate_limit_headers(decision)

    async def send_with_rl_headers(message: Message) -> None:
        if message.get("type") == "http.response.start":
            existing = list(message.get("headers", []))
            existing_names = {k.lower() for k, _ in existing}
            for k, v in extra_headers:
                if k.lower() not in existing_names:
                    existing.append((k, v))
            message = {**message, "headers": existing}
        await send(message)

    await app(scope, receive, send_with_rl_headers)


class IngressRateLimitMiddleware:
    """Pre-authentication IP rate limiter shielding login/callback and auth floods."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        store: SqliteRateLimitStore | None = None,
    ) -> None:
        self.app = app
        self._store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET")).upper()
        raw_path = str(scope.get("path", "/"))
        policy = classify_ingress_policy(method, raw_path)
        if policy is None:
            await self.app(scope, receive, send)
            return
        trusted = parse_trusted_proxy_networks(settings.RATE_LIMIT_TRUSTED_PROXIES)
        client_ip = extract_client_ip(scope, trusted)
        await _evaluate_middleware_policy(
            self.app,
            scope,
            receive,
            send,
            policy=policy,
            subject_key=f"ip:{client_ip}",
            store=self._store,
        )


class ActorRateLimitMiddleware:
    """Post-authentication route-category rate limiter keyed by verified actor/IP."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        store: SqliteRateLimitStore | None = None,
    ) -> None:
        self.app = app
        self._store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET")).upper()
        raw_path = str(scope.get("path", "/"))
        policy = classify_actor_policy(method, raw_path)
        if policy is None:
            await self.app(scope, receive, send)
            return
        trusted = parse_trusted_proxy_networks(settings.RATE_LIMIT_TRUSTED_PROXIES)
        client_ip = extract_client_ip(scope, trusted)
        subject = (
            f"ip:{client_ip}"
            if policy.identity_mode == "ip_only"
            else _resolve_verified_actor_subject(scope, client_ip)
        )
        await _evaluate_middleware_policy(
            self.app,
            scope,
            receive,
            send,
            policy=policy,
            subject_key=subject,
            store=self._store,
        )
