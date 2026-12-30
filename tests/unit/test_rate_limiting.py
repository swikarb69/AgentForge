"""Comprehensive tests for production HTTP rate limiting and anti-spoofing."""

from __future__ import annotations

import concurrent.futures
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

import backend.app.core.rate_limit as rl_mod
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


def test_concurrent_requests_enforce_exact_sqlite_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent callers hitting SQLite WAL store cannot race past ceiling."""
    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: 1_700_000_010.0)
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


def test_shared_state_across_separate_application_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two separate FastAPI app instances sharing one SQLite file share quota state."""
    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: 1_700_000_010.0)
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
    """Verify production Nginx TLS template enforces edge rate limit & clean XFF."""
    tpl = Path("deploy/nginx/agentforge-tls.conf.template").read_text(encoding="utf-8")
    assert "limit_req_zone $binary_remote_addr zone=agentforge_auth_edge" in tpl
    assert "limit_req_zone $binary_remote_addr zone=agentforge_api_edge" in tpl
    assert "limit_req_status 429;" in tpl
    assert "limit_req zone=agentforge_auth_edge" in tpl
    assert "limit_req zone=agentforge_api_edge" in tpl
    assert "location ~* ^/api/v1/auth/(login|callback)/?$" in tpl
    assert "location ~* ^/api(/|$)" in tpl
    assert "location /api/ {" not in tpl
    assert "$proxy_add_x_forwarded_for" not in tpl
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in tpl
    assert "proxy_set_header X-Real-IP $remote_addr;" in tpl
    assert 'proxy_set_header Forwarded "";' in tpl
    assert 'proxy_set_header True-Client-IP "";' in tpl
    assert 'proxy_set_header X-Client-IP "";' in tpl
    assert tpl.count("proxy_pass http://agentforge:8000;") == 2
    assert tpl.count("proxy_pass http://frontend:8080;") == 1

    edge_api_re = re.compile(r"^/api(/|$)", re.IGNORECASE)
    for api_path in (
        "/api",
        "/API",
        "/api/v1/workflows",
        "/API/v1/repositories/search",
        "/Api/unknown",
    ):
        assert edge_api_re.match(api_path) is not None
    for spa_path in ("/", "/approvals", "/settings", "/login"):
        assert edge_api_re.match(spa_path) is None

    edge_auth_re = re.compile(r"^/api/v1/auth/(login|callback)/?$", re.IGNORECASE)
    for should_match in (
        "/api/v1/auth/login",
        "/api/v1/auth/login/",
        "/api/v1/auth/callback",
        "/api/v1/auth/callback/",
        "/api/v1/AUTH/LOGIN",
        "/api/v1/Auth/Callback/",
    ):
        assert edge_auth_re.fullmatch(should_match) is not None
    for should_not_match in (
        "/api/v1/auth/session",
        "/api/v1/auth/logout",
        "/api/v1/auth/me",
        "/api/v1/auth/users",
        "/api/v1/auth/login/extra",
    ):
        assert edge_auth_re.fullmatch(should_not_match) is None


def test_private_network_spoof_and_prod_compose_subnet_pin() -> None:
    """Production Compose pins tls-proxy /32 outside dynamic pool & blocks peers."""
    import ipaddress

    import yaml

    prod_doc = yaml.safe_load(
        Path("docker-compose.prod.yml").read_text(encoding="utf-8")
    )
    internal_net = prod_doc["networks"]["agentforge-internal"]
    assert internal_net.get("internal") is True
    ipam_cfg = internal_net["ipam"]["config"][0]
    assert ipam_cfg["subnet"] == "${AGENTFORGE_INTERNAL_SUBNET:-172.30.10.0/24}"
    assert ipam_cfg["ip_range"] == "${AGENTFORGE_INTERNAL_IP_RANGE:-172.30.10.0/25}"

    # Verify static proxy IP is strictly inside subnet and outside dynamic ip_range
    proxy_ip = ipaddress.IPv4Address("172.30.10.250")
    subnet = ipaddress.IPv4Network("172.30.10.0/24")
    dyn_pool = ipaddress.IPv4Network("172.30.10.0/25")
    assert proxy_ip in subnet
    assert proxy_ip not in dyn_pool

    tls_svc = prod_doc["services"]["tls-proxy"]
    assert (
        tls_svc["networks"]["agentforge-internal"]["ipv4_address"]
        == "${TLS_PROXY_INTERNAL_IP:-172.30.10.250}"
    )
    assert tls_svc["depends_on"]["agentforge"]["condition"] == "service_healthy"
    assert tls_svc["depends_on"]["frontend"]["condition"] == "service_healthy"

    # Zero public ports on backend/frontend; edge proxy binds HTTPS only
    assert "ports" not in prod_doc["services"]["agentforge"]
    assert "ports" not in prod_doc["services"]["frontend"]
    assert "ports" not in prod_doc["services"]["execution-broker"]

    env_list = prod_doc["services"]["agentforge"]["environment"]
    proxy_entry = next(
        e for e in env_list if str(e).startswith("RATE_LIMIT_TRUSTED_PROXIES=")
    )
    for broad in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "172.30.10.0/24",
        "0.0.0.0/0",
    ):
        assert broad not in proxy_entry
    assert '["172.30.10.250/32"]' in proxy_entry
    env_joined = "\n".join(str(e) for e in env_list)
    assert "TLS_PROXY_INTERNAL_IP=${TLS_PROXY_INTERNAL_IP:-172.30.10.250}" in env_joined
    assert (
        "AGENTFORGE_INTERNAL_SUBNET=${AGENTFORGE_INTERNAL_SUBNET:-172.30.10.0/24}"
        in env_joined
    )
    assert (
        "AGENTFORGE_INTERNAL_IP_RANGE=${AGENTFORGE_INTERNAL_IP_RANGE:-172.30.10.0/25}"
        in env_joined
    )

    # Exact /32 proxy trusts ONLY tls-proxy (172.30.10.250) and ignores internal peers
    prod_trusted = parse_trusted_proxy_networks(["172.30.10.250/32"])
    scope_via_tls_proxy = {
        "type": "http",
        "client": ("172.30.10.250", 44444),
        "headers": [(b"x-forwarded-for", b"10.20.30.40")],
    }
    assert extract_client_ip(scope_via_tls_proxy, prod_trusted) == "10.20.30.40"

    # Requests directly from frontend (.3), broker (.4), or co-tenant (.99) NOT trusted
    for internal_peer in ("172.30.10.3", "172.30.10.4", "172.30.10.99"):
        scope_peer_spoof = {
            "type": "http",
            "client": (internal_peer, 44444),
            "headers": [
                (b"x-forwarded-for", b"8.8.8.8, 172.30.10.250"),
                (b"x-real-ip", b"1.1.1.1"),
                (b"forwarded", b"for=9.9.9.9"),
                (b"true-client-ip", b"4.4.4.4"),
            ],
        }
        assert extract_client_ip(scope_peer_spoof, prod_trusted) == internal_peer

    # Direct external untrusted peer attempting header spoofing
    scope_untrusted = {
        "type": "http",
        "client": ("10.20.30.40", 44444),
        "headers": [
            (b"x-forwarded-for", b"8.8.8.8"),
            (b"x-real-ip", b"1.1.1.1"),
            (b"forwarded", b"for=1.2.3.4"),
        ],
    }
    assert extract_client_ip(scope_untrusted, prod_trusted) == "10.20.30.40"


def test_exact_proxy_trust_edge_cases_and_malformed_chains() -> None:
    """Verify /32 proxy trust across mapped IPv6, malformed chains, and multi-hop."""
    prod_trusted = parse_trusted_proxy_networks(["172.30.10.250/32"])

    # 1. Exact IPv4-mapped IPv6 proxy is trusted; mapped co-tenant is rejected
    assert (
        extract_client_ip(
            {
                "type": "http",
                "client": ("::ffff:172.30.10.250", 51000),
                "headers": [(b"x-forwarded-for", b"::ffff:203.0.113.5")],
            },
            prod_trusted,
        )
        == "203.0.113.5"
    )
    assert (
        extract_client_ip(
            {
                "type": "http",
                "client": ("::ffff:172.30.10.3", 51000),
                "headers": [(b"x-forwarded-for", b"203.0.113.5")],
            },
            prod_trusted,
        )
        == "172.30.10.3"
    )

    # Mapped IPv6 /128 CIDR config unwraps symmetrically to IPv4 /32
    mapped_cidr_trusted = parse_trusted_proxy_networks(["::ffff:172.30.10.250/128"])
    assert (
        extract_client_ip(
            {
                "type": "http",
                "client": ("172.30.10.250", 51000),
                "headers": [(b"x-forwarded-for", b"203.0.113.9")],
            },
            mapped_cidr_trusted,
        )
        == "203.0.113.9"
    )

    # 2. Trusted proxy with malformed or empty headers fails safely to proxy IP
    for bad_hdrs in (
        [(b"x-forwarded-for", b"not-an-ip")],
        [(b"x-forwarded-for", b"203.0.113.5, garbage-token")],
        [(b"x-forwarded-for", b", ,")],
        [(b"x-real-ip", b"malformed-ip")],
        [(b"forwarded", b"for=8.8.8.8")],
        [(b"true-client-ip", b"8.8.8.8"), (b"x-client-ip", b"1.1.1.1")],
    ):
        assert (
            extract_client_ip(
                {
                    "type": "http",
                    "client": ("172.30.10.250", 51000),
                    "headers": bad_hdrs,
                },
                prod_trusted,
            )
            == "172.30.10.250"
        )

    # 3. Explicitly configured multi-hop chain [LB/32, tls-proxy/32] walks RTL safely
    multi_hop_trusted = parse_trusted_proxy_networks(
        ["198.51.100.10/32", "172.30.10.250/32"]
    )
    assert (
        extract_client_ip(
            {
                "type": "http",
                "client": ("172.30.10.250", 51000),
                "headers": [
                    (
                        b"x-forwarded-for",
                        b"8.8.8.8, 203.0.113.42, 198.51.100.10",
                    )
                ],
            },
            multi_hop_trusted,
        )
        == "203.0.113.42"
    )


def test_ipv4_mapped_ipv6_client_and_proxy_normalization() -> None:
    """IPv4-mapped IPv6 addresses normalize consistently with IPv4 CIDRs."""
    trusted = parse_trusted_proxy_networks(["172.30.10.250/32"])

    # Trusted proxy connecting via IPv4-mapped IPv6 unwraps cleanly and matches CIDR
    mapped_proxy_scope = {
        "type": "http",
        "client": ("::ffff:172.30.10.250", 51000),
        "headers": [(b"x-forwarded-for", b"203.0.113.5")],
    }
    assert extract_client_ip(mapped_proxy_scope, trusted) == "203.0.113.5"

    # Normal IPv4 trusted proxy behaves identically
    v4_proxy_scope = {
        "type": "http",
        "client": ("172.30.10.250", 51000),
        "headers": [(b"x-forwarded-for", b"203.0.113.5")],
    }
    assert extract_client_ip(v4_proxy_scope, trusted) == "203.0.113.5"

    # Untrusted ::ffff:<client> shares exact IPv4 identity & ignores spoof headers
    untrusted_mapped = {
        "type": "http",
        "client": ("::ffff:198.51.100.42", 52000),
        "headers": [(b"x-forwarded-for", b"9.9.9.9")],
    }
    assert extract_client_ip(untrusted_mapped, trusted) == "198.51.100.42"

    # Native IPv6 address remains canonical IPv6
    native_v6 = {
        "type": "http",
        "client": ("172.30.10.250", 52000),
        "headers": [(b"x-forwarded-for", b"2001:0db8::1")],
    }
    assert extract_client_ip(native_v6, trusted) == "2001:db8::1"

    # Invalid mapped input fails safely to unknown / peer IP
    bad_mapped = {"type": "http", "client": ("::ffff:999.999.1.1", 52000)}
    assert extract_client_ip(bad_mapped, trusted) == "unknown"


def test_expensive_repository_and_issue_context_routes_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repo search and issue context classify as ai_expensive (20/60s), not 120."""
    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: 1_700_000_010.0)
    expensive_paths = (
        "/api/v1/repositories/search",
        "/api/v1/issues/context",
        "/api/v1/generation/create",
        "/api/v1/debugging/repair",
        "/api/v1/execution/create",
        "/api/v1/planning/create",
        "/api/v1/reviews/create",
        "/api/v1/reviews",
        "/api/v1/issues/analyze",
        "/api/v1/repositories/analyze",
        "/api/v1/workflows",
        "/api/v1/repositories/%73earch",
        "/api/v1/issues/%63ontext/",
        "http://testserver//api/v1//repositories/search/",
    )
    for raw in expensive_paths:
        # Check normalized / decoded path behavior as seen by ASGI server
        cleaned = (
            raw.replace("http://testserver", "").replace("%73", "s").replace("%63", "c")
        )
        policy = classify_actor_policy("POST", cleaned)
        assert policy is not None
        assert policy.name == "ai_expensive", f"Unexpected policy for {raw}: {policy}"
        assert policy.max_requests == settings.RATE_LIMIT_EXPENSIVE_MAX
        assert policy.max_requests != settings.RATE_LIMIT_DEFAULT_MAX

    # Real app route enforcement: URL-encoded + trailing variants hit expensive quota
    reset_rate_limit_store()
    saved = _override_settings(RATE_LIMIT_EXPENSIVE_MAX=2, RATE_LIMIT_DEFAULT_MAX=50)
    try:
        with TestClient(app) as client:
            r1 = client.post(
                "/api/v1/repositories/search",
                json={"repository_path": ".", "query": "main", "limit": 1},
            )
            r2 = client.post(
                "/api/v1/issues/%63ontext",
                json={"repository_path": ".", "title": "test", "description": "desc"},
            )
            r3 = client.post(
                "/api/v1/repositories/%73earch",
                json={"repository_path": ".", "query": "main", "limit": 1},
            )
            assert r1.headers["X-RateLimit-Limit"] == "2"
            assert r2.headers["X-RateLimit-Limit"] == "2"
            assert r3.status_code == 429

            # Unexpected HTTP methods cannot invoke repo search or generation handlers
            reset_rate_limit_store()
            assert client.get("/api/v1/repositories/search").status_code == 405
            assert client.put("/api/v1/generation/create", json={}).status_code == 405

            # Governance state transitions remain under governance_write
            for gov_post in (
                "/api/v1/workflows/wf-1/pause",
                "/api/v1/workflows/wf-1/resume",
                "/api/v1/workflows/wf-1/cancel",
                "/api/v1/approval/requests",
                "/api/v1/approval/requests/apr-1/release",
            ):
                gov_pol = classify_actor_policy("POST", gov_post)
                assert gov_pol is not None and gov_pol.name == "governance_write"
    finally:
        reset_rate_limit_store()
        _restore_settings(saved)


def test_oidc_api_key_fallback_and_actor_identity_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid fallback X-API-Key sets api_key_authenticated without impersonation."""
    from unittest.mock import AsyncMock, patch

    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: 1_700_000_010.0)
    saved = _override_settings(
        OIDC_ENABLED=True,
        API_KEY_AUTH_ENABLED=True,
        API_KEY=SecretStr("valid-service-key-secret"),
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_EXPENSIVE_MAX=2,
        RATE_LIMIT_DEFAULT_MAX=2,
        RATE_LIMIT_TRUSTED_PROXIES=[],
    )
    try:
        store = SqliteRateLimitStore(db_path=":memory:")
        sub_app = FastAPI()
        seen_auth_states: list[tuple[bool, object]] = []

        @sub_app.get("/api/v1/ping")
        def _ping(request: Request) -> dict[str, bool]:
            seen_auth_states.append(
                (
                    bool(getattr(request.state, "api_key_authenticated", False)),
                    getattr(request.state, "oidc_actor", None),
                )
            )
            return {"ok": True}

        sub_app.add_middleware(ActorRateLimitMiddleware, store=store)
        sub_app.add_middleware(APIKeyAuthMiddleware)
        sub_app.add_middleware(IngressRateLimitMiddleware, store=store)
        client = TestClient(sub_app)

        # 1. Invalid Bearer + Valid X-API-Key passes fallback cleanly
        with patch(
            "backend.app.api.routes.auth.resolve_authenticated_actor",
            new=AsyncMock(side_effect=RuntimeError("invalid jwt")),
        ):
            r_fb = client.get(
                "/api/v1/ping",
                headers={
                    "Authorization": "Bearer forged.jwt.token",
                    "X-API-Key": "valid-service-key-secret",
                    "X-Actor-Token": "admin_user",
                },
            )
            assert r_fb.status_code == 200
            assert seen_auth_states[-1] == (True, None)

            # Invalid API key fallback rejects cleanly with 401 and sets nothing
            r_bad = client.get(
                "/api/v1/ping",
                headers={
                    "Authorization": "Bearer forged.jwt.token",
                    "X-API-Key": "wrong-key",
                },
            )
            assert r_bad.status_code == 401

        # 2. Separate bucket from verified OIDC actor on the same client IP
        oidc_actor = UserIdentity(
            actor_id="oidc-alice",
            username="alice",
            display_name="Alice",
            roles=[ApprovalRole.REQUESTER],
            is_authenticated=True,
            auth_provider="keycloak",
        )
        with patch(
            "backend.app.api.routes.auth.resolve_authenticated_actor",
            new=AsyncMock(return_value=oidc_actor),
        ):
            o1 = client.get(
                "/api/v1/ping", headers={"Authorization": "Bearer real.oidc.jwt"}
            )
            o2 = client.get(
                "/api/v1/ping", headers={"Authorization": "Bearer real.oidc.jwt"}
            )
            o3 = client.get(
                "/api/v1/ping", headers={"Authorization": "Bearer real.oidc.jwt"}
            )
            assert o1.status_code == 200
            assert o2.status_code == 200
            assert o3.status_code == 429

        # API-key service client still has remaining quota (1/2 used earlier)
        r_svc = client.get(
            "/api/v1/ping", headers={"X-API-Key": "valid-service-key-secret"}
        )
        assert r_svc.status_code == 200
        assert r_svc.headers["X-RateLimit-Remaining"] == "0"
    finally:
        _restore_settings(saved)


def test_multiprocess_sqlite_cold_init_and_concurrency() -> None:
    """Multiple OS processes starting cold share one SQLite DB without over-admit."""
    worker_code = (
        "import sys; "
        "from backend.app.core.rate_limit import "
        "RateLimitPolicy, SqliteRateLimitStore; "
        "p = RateLimitPolicy(name='ai_expensive', max_requests=5, "
        "window_seconds=60, identity_mode='actor_or_ip', fail_closed=True); "
        "s = SqliteRateLimitStore(db_path=sys.argv[1]); "
        "print(sum(1 for _ in range(8) "
        "if s.check_and_increment(p, subject_key='actor:mp', "
        "now=1700000010.0).allowed))"
    )
    with tempfile.TemporaryDirectory() as td:
        db_path = str(Path(td) / "mp_unit.db")
        procs = [
            subprocess.Popen(  # noqa: S603
                [sys.executable, "-c", worker_code, db_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(4)
        ]
        total_allowed = 0
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            assert proc.returncode == 0, err
            total_allowed += int(out.strip())
        assert total_allowed == 5


def test_full_middleware_pipeline_proxy_trust_and_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise full ASGI middleware pipeline with exact 172.30.10.250/32 trust."""
    import asyncio
    from unittest.mock import AsyncMock, patch

    from backend.app.approval.exceptions import IdentityVerificationError

    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: 1_700_000_010.0)
    db_file = tmp_path / "middleware_proxy_audit.db"
    saved = _override_settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_FAIL_CLOSED=True,
        RATE_LIMIT_AUTH_LOGIN_MAX=2,
        RATE_LIMIT_EXPENSIVE_MAX=2,
        RATE_LIMIT_IP_MAX=100,
        RATE_LIMIT_WINDOW_SECONDS=60,
        RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"],
        OIDC_ENABLED=True,
        API_KEY_AUTH_ENABLED=True,
        API_KEY=SecretStr("service-key-audit-secret"),
    )

    try:
        store = SqliteRateLimitStore(db_path=db_file)
        sub_app = FastAPI()

        @sub_app.get("/api/v1/auth/login")
        def _login() -> dict[str, bool]:
            return {"ok": True}

        @sub_app.post("/api/v1/workflows")
        def _workflows(request: Request) -> dict[str, str]:
            actor = getattr(request.state, "oidc_actor", None)
            if actor is not None:
                return {"identity": f"oidc:{actor.actor_id}"}
            if getattr(request.state, "api_key_authenticated", False):
                return {"identity": "service:api_key"}
            return {"identity": "anonymous"}

        sub_app.add_middleware(ActorRateLimitMiddleware, store=store)
        sub_app.add_middleware(APIKeyAuthMiddleware)
        sub_app.add_middleware(IngressRateLimitMiddleware, store=store)

        async def _send_asgi(
            method: str,
            path: str,
            peer_ip: str,
            headers: list[tuple[bytes, bytes]],
        ) -> tuple[int, dict[str, str]]:
            status_code = 0
            resp_headers: dict[str, str] = {}
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "headers": headers,
                "client": (peer_ip, 44444),
                "server": ("agentforge", 8000),
            }

            async def _receive() -> dict[str, object]:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg: dict[str, object]) -> None:
                nonlocal status_code
                if msg["type"] == "http.response.start":
                    status_code = int(msg["status"])  # type: ignore[arg-type]
                    for k, v in msg.get("headers", []):  # type: ignore[attr-defined]
                        resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")

            await sub_app(scope, _receive, _send)
            return status_code, resp_headers

        async def _exercise() -> None:
            # 1-2 & 7: Trusted proxy (172.30.10.250 and ::ffff:172.30.10.250)
            # resolves client 203.0.113.10 and shares bucket across IPv4/mapped IPv6
            s1, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "172.30.10.250",
                [(b"x-forwarded-for", b"203.0.113.10")],
            )
            s2, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "::ffff:172.30.10.250",
                [(b"x-forwarded-for", b"::ffff:203.0.113.10")],
            )
            s3, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "172.30.10.250",
                [(b"x-forwarded-for", b"203.0.113.10")],
            )
            assert (s1, s2, s3) == (200, 200, 429)

            # 3: Different forwarded client receives separate bucket
            s_other, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "172.30.10.250",
                [(b"x-forwarded-for", b"203.0.113.11")],
            )
            assert s_other == 200

            # 4-6 & 9: Frontend (.3), Broker (.4), Co-tenant (.99), Direct external
            # cannot forge XFF/X-Real-IP/Forwarded or impersonate proxy
            for spoof_peer in (
                "172.30.10.3",
                "172.30.10.4",
                "172.30.10.99",
                "198.51.100.77",
            ):
                p1, _ = await _send_asgi(
                    "GET",
                    "/api/v1/auth/login",
                    spoof_peer,
                    [
                        (b"x-forwarded-for", b"198.51.100.1, 172.30.10.250"),
                        (b"x-real-ip", b"198.51.100.2"),
                        (b"forwarded", b"for=198.51.100.3"),
                    ],
                )
                p2, _ = await _send_asgi(
                    "GET",
                    "/api/v1/auth/login",
                    spoof_peer,
                    [(b"x-forwarded-for", b"198.51.100.4")],
                )
                p3, _ = await _send_asgi(
                    "GET",
                    "/api/v1/auth/login",
                    spoof_peer,
                    [(b"x-forwarded-for", b"198.51.100.5")],
                )
                assert (p1, p2, p3) == (200, 200, 429), f"Spoof bypass for {spoof_peer}"

            # 8: Invalid/malformed XFF from trusted proxy fails safely to 172.30.10.250
            m1, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "172.30.10.250",
                [(b"x-forwarded-for", b"not-an-ip")],
            )
            m2, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "172.30.10.250",
                [(b"x-forwarded-for", b"203.0.113.55, garbage")],
            )
            m3, _ = await _send_asgi(
                "GET",
                "/api/v1/auth/login",
                "172.30.10.250",
                [(b"x-real-ip", b"invalid-real-ip")],
            )
            assert (m1, m2, m3) == (200, 200, 429)

            # 10: API-key fallback stays isolated from OIDC actor; invalid Bearer -> 401
            with patch(
                "backend.app.api.routes.auth.resolve_authenticated_actor",
                new=AsyncMock(side_effect=IdentityVerificationError("invalid jwt")),
            ):
                bad_jwt, _ = await _send_asgi(
                    "POST",
                    "/api/v1/workflows",
                    "172.30.10.250",
                    [
                        (b"x-forwarded-for", b"203.0.113.20"),
                        (b"authorization", b"Bearer forged.jwt"),
                    ],
                )
                assert bad_jwt == 401

            oidc_alice = UserIdentity(
                actor_id="oidc-alice",
                username="alice",
                display_name="Alice",
                roles=[ApprovalRole.REQUESTER],
                is_authenticated=True,
                auth_provider="keycloak",
            )
            with patch(
                "backend.app.api.routes.auth.resolve_authenticated_actor",
                new=AsyncMock(return_value=oidc_alice),
            ):
                a1, h1 = await _send_asgi(
                    "POST",
                    "/api/v1/workflows",
                    "172.30.10.250",
                    [
                        (b"x-forwarded-for", b"203.0.113.20"),
                        (b"authorization", b"Bearer real.oidc.jwt"),
                    ],
                )
                a2, _ = await _send_asgi(
                    "POST",
                    "/api/v1/workflows",
                    "172.30.10.250",
                    [
                        (b"x-forwarded-for", b"203.0.113.20"),
                        (b"authorization", b"Bearer real.oidc.jwt"),
                    ],
                )
                a3, _ = await _send_asgi(
                    "POST",
                    "/api/v1/workflows",
                    "172.30.10.250",
                    [
                        (b"x-forwarded-for", b"203.0.113.20"),
                        (b"authorization", b"Bearer real.oidc.jwt"),
                    ],
                )
                assert h1.get("x-ratelimit-limit") == "2"
                assert (a1, a2, a3) == (200, 200, 429)

            # Same forwarded client IP using static API key keeps independent quota
            k1, hk1 = await _send_asgi(
                "POST",
                "/api/v1/workflows",
                "172.30.10.250",
                [
                    (b"x-forwarded-for", b"203.0.113.20"),
                    (b"x-api-key", b"service-key-audit-secret"),
                ],
            )
            k2, _ = await _send_asgi(
                "POST",
                "/api/v1/workflows",
                "172.30.10.250",
                [
                    (b"x-forwarded-for", b"203.0.113.20"),
                    (b"x-api-key", b"service-key-audit-secret"),
                ],
            )
            k3, _ = await _send_asgi(
                "POST",
                "/api/v1/workflows",
                "172.30.10.250",
                [
                    (b"x-forwarded-for", b"203.0.113.20"),
                    (b"x-api-key", b"service-key-audit-secret"),
                ],
            )
            assert hk1.get("x-ratelimit-limit") == "2"
            assert (k1, k2, k3) == (200, 200, 429)

        asyncio.run(_exercise())
    finally:
        store.reset()
        _restore_settings(saved)


def test_rate_limit_window_boundary_transitions_deterministically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fixed 60s window blocks near boundary and resets deterministically at :00."""
    clock = {"now": 1_700_000_038.0}
    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: clock["now"])
    reset_rate_limit_store()
    saved = _override_settings(RATE_LIMIT_EXPENSIVE_MAX=2, RATE_LIMIT_DEFAULT_MAX=50)
    try:
        with TestClient(app) as client:
            r1 = client.post(
                "/api/v1/repositories/search",
                json={"repository_path": ".", "query": "main", "limit": 1},
            )
            clock["now"] = 1_700_000_039.9
            r2 = client.post(
                "/api/v1/repositories/search",
                json={"repository_path": ".", "query": "main", "limit": 1},
            )
            r3 = client.post(
                "/api/v1/repositories/search",
                json={"repository_path": ".", "query": "main", "limit": 1},
            )
            assert (r1.status_code, r2.status_code, r3.status_code) == (200, 200, 429)

            # Advance across fixed 60s window boundary (1_700_000_040 % 60 == 0)
            clock["now"] = 1_700_000_040.0
            r4 = client.post(
                "/api/v1/repositories/search",
                json={"repository_path": ".", "query": "main", "limit": 1},
            )
            assert r4.status_code == 200
            assert r4.headers["X-RateLimit-Remaining"] == "1"
    finally:
        reset_rate_limit_store()
        _restore_settings(saved)


def test_rate_limit_test_order_independence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Store reset isolates sequential runs across identical fixed windows."""
    monkeypatch.setattr(rl_mod, "_current_timestamp", lambda: 1_700_000_015.0)
    saved = _override_settings(
        RATE_LIMIT_AUTH_LOGIN_MAX=1, RATE_LIMIT_WINDOW_SECONDS=60
    )
    try:
        client = TestClient(_build_isolated_app(store=SqliteRateLimitStore(":memory:")))
        assert client.get("/api/v1/auth/login").status_code == 200
        assert client.get("/api/v1/auth/login").status_code == 429

        # Separate store / fresh test sees full quota even at identical timestamp
        fresh_client = TestClient(
            _build_isolated_app(store=SqliteRateLimitStore(":memory:"))
        )
        assert fresh_client.get("/api/v1/auth/login").status_code == 200
    finally:
        reset_rate_limit_store()
        _restore_settings(saved)
