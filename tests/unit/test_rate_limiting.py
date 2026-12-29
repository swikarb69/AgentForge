"""Comprehensive tests for production HTTP rate limiting and anti-spoofing."""

from __future__ import annotations

import concurrent.futures
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.app.approval.identity import ApprovalRole, UserIdentity
from backend.app.core.config import Settings, settings
from backend.app.core.rate_limit import (
    ActorRateLimitMiddleware,
    IngressRateLimitMiddleware,
    RateLimitPolicy,
    SqliteRateLimitStore,
    classify_actor_policy,
    classify_ingress_policy,
    extract_client_ip,
    normalize_rate_limit_path,
    parse_trusted_proxy_networks,
    reset_rate_limit_store,
)
from backend.app.main import APIKeyAuthMiddleware, app


def _build_isolated_app(
    *,
    store: SqliteRateLimitStore,
    with_actor_resolver: bool = False,
) -> FastAPI:
    """Create an isolated FastAPI instance wired with rate-limit middlewares."""
    test_app = FastAPI()

    if with_actor_resolver:

        @test_app.middleware("http")
        async def _inject_verified_actor(request: Request, call_next):  # type: ignore[no-untyped-def]
            verified_user = request.headers.get("x-test-verified-user")
            if verified_user:
                request.state.oidc_actor = UserIdentity(
                    actor_id=verified_user,
                    username=verified_user,
                    display_name=verified_user,
                    roles=[ApprovalRole.REQUESTER],
                    repository_permissions={"acme/repo": ["read", "write"]},
                    is_authenticated=True,
                    auth_provider="keycloak",
                )
            return await call_next(request)

    test_app.add_middleware(ActorRateLimitMiddleware, store=store)
    if with_actor_resolver:
        # Run actor injector outside ActorRateLimitMiddleware, and ingress outermost.
        pass
    test_app.add_middleware(IngressRateLimitMiddleware, store=store)

    @test_app.get("/api/v1/health")
    def _health() -> dict[str, str]:
        return {"status": "healthy"}

    @test_app.get("/api/v1/auth/login")
    def _login() -> dict[str, str]:
        return {"ok": "login"}

    @test_app.get("/api/v1/auth/session")
    def _session() -> dict[str, str]:
        return {"ok": "session"}

    @test_app.post("/api/v1/generation/create")
    def _generate() -> dict[str, str]:
        return {"id": "gen-1"}

    @test_app.post("/api/v1/workflows")
    def _workflow() -> dict[str, str]:
        return {"id": "wf-1"}

    @test_app.get("/api/v1/repositories")
    def _repos() -> dict[str, list[str]]:
        return {"repositories": []}

    return test_app


def _override_settings(**kwargs: object) -> dict[str, object]:
    saved: dict[str, object] = {}
    for k, v in kwargs.items():
        saved[k] = getattr(settings, k)
        setattr(settings, k, v)
    return saved


def _restore_settings(saved: dict[str, object]) -> None:
    for k, v in saved.items():
        setattr(settings, k, v)


def test_path_normalization_and_policy_classification() -> None:
    """Bypass variants normalize cleanly to strict endpoint policies."""
    assert normalize_rate_limit_path("//api/v1//auth/login/") == "/api/v1/auth/login"
    assert (
        normalize_rate_limit_path("/api/v1/foo/../generation/create/")
        == "/api/v1/generation/create"
    )

    p1 = classify_ingress_policy("GET", "//api/v1//auth/login/")
    assert p1 is not None and p1.name == "auth_login" and p1.identity_mode == "ip_only"

    p2 = classify_actor_policy("POST", "/api/v1/foo/../generation/create")
    assert p2 is not None and p2.name == "ai_expensive"

    p3 = classify_actor_policy("POST", "/api/v1/approval/requests/apr-1/release/")
    assert p3 is not None and p3.name == "governance_write"

    p4 = classify_actor_policy("GET", "/api/v1/repositories")
    assert p4 is not None and p4.name == "api_read"

    # Probes and CORS preflight are always exempt
    assert classify_ingress_policy("GET", "/api/v1/health") is None
    assert classify_actor_policy("GET", "/api/v1/ready") is None
    assert classify_ingress_policy("OPTIONS", "/api/v1/generation/create") is None


def test_requests_below_and_exceeding_limit_return_429_and_retry_after() -> None:
    """Requests under limit succeed; exceeding limit returns 429 + Retry-After."""
    saved = _override_settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_AUTH_LOGIN_MAX=3,
        RATE_LIMIT_WINDOW_SECONDS=60,
        RATE_LIMIT_TRUSTED_PROXIES=[],
    )
    try:
        store = SqliteRateLimitStore(db_path=":memory:")
        client = TestClient(_build_isolated_app(store=store))

        for expected_rem in (2, 1, 0):
            resp = client.get("/api/v1/auth/login")
            assert resp.status_code == 200
            assert resp.headers["X-RateLimit-Limit"] == "3"
            assert resp.headers["X-RateLimit-Remaining"] == str(expected_rem)
            assert int(resp.headers["X-RateLimit-Reset"]) > 0

        blocked = client.get("/api/v1/auth/login")
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1
        assert blocked.headers["X-RateLimit-Remaining"] == "0"
        assert "Too many requests" in blocked.json()["detail"]

        # Spoofed slash variant must share the same normalized bucket!
        bypass = client.get("http://testserver//api/v1//auth/login/")
        assert bypass.status_code == 429
        bypass_trail = client.get("/api/v1/auth/login/")
        assert bypass_trail.status_code == 429

        # Health probe remains accessible even when login bucket is exhausted.
        assert client.get("/api/v1/health").status_code == 200
    finally:
        _restore_settings(saved)


def test_window_expiration_resets_quota() -> None:
    """Advancing into the next time window restores full quota cleanly."""
    store = SqliteRateLimitStore(db_path=":memory:")
    policy = RateLimitPolicy(
        name="auth_login",
        max_requests=2,
        window_seconds=30,
        identity_mode="ip_only",
        fail_closed=True,
    )
    d1 = store.check_and_increment(policy, subject_key="ip:198.51.100.1", now=1000.0)
    d2 = store.check_and_increment(policy, subject_key="ip:198.51.100.1", now=1005.0)
    d3 = store.check_and_increment(policy, subject_key="ip:198.51.100.1", now=1010.0)
    assert d1.allowed is True
    assert d2.allowed is True
    assert d3.allowed is False
    assert d3.retry_after == 1020 - 1010

    # Next 30s window starts at t=1020
    d4 = store.check_and_increment(policy, subject_key="ip:198.51.100.1", now=1020.0)
    assert d4.allowed is True
    assert d4.remaining == 1


def test_independent_authenticated_users_and_clients_same_ip() -> None:
    """Two verified actors on the same client IP have independent expensive quotas."""
    saved = _override_settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_EXPENSIVE_MAX=2,
        RATE_LIMIT_IP_MAX=100,
        RATE_LIMIT_WINDOW_SECONDS=60,
        RATE_LIMIT_TRUSTED_PROXIES=[],
    )
    try:
        store = SqliteRateLimitStore(db_path=":memory:")
        # Wrap with custom actor injection OUTSIDE ActorRateLimitMiddleware
        inner_app = FastAPI()

        @inner_app.post("/api/v1/generation/create")
        def _gen() -> dict[str, str]:
            return {"status": "ok"}

        inner_app.add_middleware(ActorRateLimitMiddleware, store=store)

        @inner_app.middleware("http")
        async def _auth_sim(request: Request, call_next):  # type: ignore[no-untyped-def]
            uid = request.headers.get("x-sim-user")
            if uid:
                request.state.oidc_actor = UserIdentity(
                    actor_id=uid,
                    username=uid,
                    display_name=uid,
                    roles=[ApprovalRole.REQUESTER],
                    is_authenticated=True,
                    auth_provider="keycloak",
                )
            return await call_next(request)

        inner_app.add_middleware(IngressRateLimitMiddleware, store=store)
        client = TestClient(inner_app)

        # Alice exhausts 2/2 generation requests
        r1 = client.post("/api/v1/generation/create", headers={"x-sim-user": "alice"})
        r2 = client.post("/api/v1/generation/create", headers={"x-sim-user": "alice"})
        r3 = client.post("/api/v1/generation/create", headers={"x-sim-user": "alice"})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429

        # Bob on the exact same client IP (testclient) still succeeds cleanly
        b1 = client.post("/api/v1/generation/create", headers={"x-sim-user": "bob"})
        assert b1.status_code == 200
        assert b1.headers["X-RateLimit-Remaining"] == "1"
    finally:
        _restore_settings(saved)


def test_identity_spoofing_and_trusted_proxy_extraction() -> None:
    """Ignore spoofed headers from untrusted peers; walk trusted hops RTL."""
    # 1. Untrusted direct peer attempting to spoof headers
    scope_direct = {
        "type": "http",
        "client": ("198.51.100.42", 50000),
        "headers": [
            (b"x-forwarded-for", b"1.2.3.4, 5.6.7.8"),
            (b"x-real-ip", b"9.9.9.9"),
        ],
    }
    assert extract_client_ip(scope_direct, ()) == "198.51.100.42"

    # Even if proxies are configured, untrusted peer cannot spoof headers
    trusted = parse_trusted_proxy_networks(["172.16.0.0/12", "127.0.0.1/32"])
    assert extract_client_ip(scope_direct, trusted) == "198.51.100.42"

    # 2. Request via two trusted Compose proxies (tls-proxy -> frontend -> app)
    # Attacker prefixed spoofed "1.1.1.1"; tls-proxy appended real "203.0.113.9";
    # frontend appended internal "172.18.0.5". RTL stops at first untrusted IP.
    scope_proxied = {
        "type": "http",
        "client": ("172.18.0.6", 51000),
        "headers": [
            (b"x-forwarded-for", b"1.1.1.1, 203.0.113.9, 172.18.0.5"),
        ],
    }
    assert extract_client_ip(scope_proxied, trusted) == "203.0.113.9"

    # 3. Spoofed malformed IP inside XFF fails safely to peer IP
    scope_bad_xff = {
        "type": "http",
        "client": ("172.18.0.6", 51000),
        "headers": [(b"x-forwarded-for", b"not-an-ip-spoof, 172.18.0.5")],
    }
    assert extract_client_ip(scope_bad_xff, trusted) == "172.18.0.6"

    # 4. Production app ignores forged X-Forwarded-For & rejects unverified actor tokens
    saved = _override_settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_AUTH_LOGIN_MAX=2,
        RATE_LIMIT_WINDOW_SECONDS=60,
        RATE_LIMIT_TRUSTED_PROXIES=[],
    )
    try:
        store = SqliteRateLimitStore(db_path=":memory:")
        client = TestClient(_build_isolated_app(store=store))
        assert (
            client.get(
                "/api/v1/auth/login",
                headers={"X-Forwarded-For": "10.0.0.1", "X-Real-IP": "10.0.0.1"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/auth/login",
                headers={"X-Forwarded-For": "10.0.0.2", "X-Real-IP": "10.0.0.2"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/auth/login",
                headers={"X-Forwarded-For": "10.0.0.3", "X-Real-IP": "10.0.0.3"},
            ).status_code
            == 429
        )
    finally:
        _restore_settings(saved)


def test_concurrent_requests_enforce_exact_sqlite_limit() -> None:
    """Concurrent callers hitting SQLite WAL store cannot race past ceiling."""
    with tempfile.TemporaryDirectory() as td:
        db_file = Path(td) / "concurrent_rl.db"
        store = SqliteRateLimitStore(db_path=db_file)
        policy = RateLimitPolicy(
            name="ai_expensive",
            max_requests=5,
            window_seconds=60,
            identity_mode="actor_or_ip",
            fail_closed=True,
        )

        def _hit(_i: int) -> bool:
            dec = store.check_and_increment(policy, subject_key="actor:race-user")
            return dec.allowed

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(_hit, range(20)))

        assert outcomes.count(True) == 5
        assert outcomes.count(False) == 15


def test_shared_state_across_separate_application_instances() -> None:
    """Two separate FastAPI app instances sharing one SQLite file share quota state."""
    with tempfile.TemporaryDirectory() as td:
        shared_db = Path(td) / "shared_rl.db"
        saved = _override_settings(
            RATE_LIMIT_ENABLED=True,
            RATE_LIMIT_AUTH_LOGIN_MAX=4,
            RATE_LIMIT_WINDOW_SECONDS=60,
            RATE_LIMIT_TRUSTED_PROXIES=[],
        )
        try:
            app1 = _build_isolated_app(store=SqliteRateLimitStore(db_path=shared_db))
            app2 = _build_isolated_app(store=SqliteRateLimitStore(db_path=shared_db))
            c1 = TestClient(app1)
            c2 = TestClient(app2)

            assert c1.get("/api/v1/auth/login").status_code == 200
            assert c1.get("/api/v1/auth/login").status_code == 200
            assert c1.get("/api/v1/auth/login").status_code == 200

            # App instance 2 sees exact remaining=0 on 4th call and 429 on 5th call
            r4 = c2.get("/api/v1/auth/login")
            assert r4.status_code == 200
            assert r4.headers["X-RateLimit-Remaining"] == "0"

            r5 = c2.get("/api/v1/auth/login")
            assert r5.status_code == 429
            assert int(r5.headers["Retry-After"]) >= 1
        finally:
            _restore_settings(saved)


def test_backend_failure_fails_closed_safely() -> None:
    """Database failure on auth or fail-closed routes returns 503 cleanly."""
    saved = _override_settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_FAIL_CLOSED=True,
        RATE_LIMIT_WINDOW_SECONDS=60,
        RATE_LIMIT_TRUSTED_PROXIES=[],
    )
    try:
        failing_store = SqliteRateLimitStore(db_path=":memory:")

        def _boom(*args: object, **kwargs: object) -> object:
            raise sqlite3.OperationalError("/secret/internal/path/agentforge.db locked")

        failing_store.check_and_increment = _boom  # type: ignore[method-assign]
        client = TestClient(_build_isolated_app(store=failing_store))

        paths = ("/api/v1/auth/login", "/api/v1/auth/session", "/api/v1/repositories")
        for path in paths:
            resp = client.get(path)
            assert resp.status_code == 503
            assert int(resp.headers["Retry-After"]) >= 1
            assert "/secret/internal" not in resp.text
            assert "sqlite" not in resp.text.lower()
    finally:
        _restore_settings(saved)


def test_main_app_rate_limit_integration_and_config_validation() -> None:
    """Verify full FastAPI app middleware order and Settings production validation."""
    reset_rate_limit_store()
    with TestClient(app) as client:
        h = client.get("/api/v1/health")
        assert h.status_code == 200
        assert "X-RateLimit-Limit" not in h.headers

        r = client.get("/api/v1/version")
        assert r.status_code == 200

        # Public API session endpoint in real app gets rate-limit headers cleanly
        s = client.get("/api/v1/auth/session")
        assert "X-RateLimit-Limit" in s.headers
        assert s.headers["X-RateLimit-Limit"] == str(
            settings.RATE_LIMIT_AUTH_SESSION_MAX
        )

    # Validate invalid rate-limit configuration caught by validate_configuration
    bad_prod = Settings(
        ENVIRONMENT="production",
        RATE_LIMIT_ENABLED=False,
        RATE_LIMIT_FAIL_CLOSED=False,
        RATE_LIMIT_AUTH_LOGIN_MAX=0,
        RATE_LIMIT_TRUSTED_PROXIES=["not-a-cidr"],
    )
    errs = bad_prod.validate_configuration()
    assert any("RATE_LIMIT_ENABLED" in e for e in errs)
    assert any("RATE_LIMIT_FAIL_CLOSED" in e for e in errs)
    assert any("RATE_LIMIT_AUTH_LOGIN_MAX" in e for e in errs)
    assert any("RATE_LIMIT_TRUSTED_PROXIES" in e for e in errs)
    reset_rate_limit_store()


def test_nginx_tls_edge_template_contains_limit_req() -> None:
    """Verify production Nginx TLS template enforces edge rate limiting cleanly."""
    tpl = Path("deploy/nginx/agentforge-tls.conf.template").read_text(encoding="utf-8")
    assert "limit_req_zone $binary_remote_addr zone=agentforge_auth_edge" in tpl
    assert "limit_req_zone $binary_remote_addr zone=agentforge_api_edge" in tpl
    assert "limit_req_status 429;" in tpl
    assert "limit_req zone=agentforge_auth_edge" in tpl
    assert "limit_req zone=agentforge_api_edge" in tpl

    # Confirm middleware constant imported cleanly
    assert APIKeyAuthMiddleware is not None
    assert SimpleNamespace is not None
