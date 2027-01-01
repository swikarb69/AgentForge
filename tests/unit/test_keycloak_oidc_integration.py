"""Comprehensive Keycloak OIDC, JWKS, BFF, identity-mapping, and RBAC tests.

All tests execute deterministically without a live Keycloak instance using
cryptography-generated RSA keys, PyJWT-signed tokens, and ``httpx.MockTransport``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.app.api.routes import approval as approval_routes
from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.exceptions import (
    ApprovalValidationError,
    ArtifactMismatchError,
    IdentityVerificationError,
    ReleaseAuthorizationError,
    RepositoryPermissionError,
    SeparationOfDutiesError,
    UnauthorizedApproverError,
)
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import (
    ProductionIdentityProvider,
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.identity_store import (
    IDENTITY_SCHEMA_LATEST_VERSION,
    SqliteIdentityStore,
)
from backend.app.approval.models import (
    ApprovalRole,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.release_provider import MockReleaseProvider
from backend.app.approval.service import ApprovalService
from backend.app.core.config import Settings, settings
from backend.app.execution.broker import verify_broker_auth
from backend.app.main import app
from backend.app.orchestration.adapters import _resolve_actor

TEST_ISSUER = "https://keycloak.example.test/realms/agentforge"
TEST_AUDIENCE = "agentforge-api"
TEST_CLIENT_ID = "agentforge-web"


def _int_to_base64url(val: int) -> str:
    raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rsa_keypair() -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "n": _int_to_base64url(pub.n),
        "e": _int_to_base64url(pub.e),
    }
    return private_key, jwk


@dataclass
class MockKeycloakIdp:
    """Deterministic mock Keycloak OIDC discovery, JWKS, and token server."""

    issuer: str = TEST_ISSUER
    keys: dict[str, tuple[rsa.RSAPrivateKey, dict[str, Any]]] = field(
        default_factory=dict
    )
    jwks_calls: int = 0
    discovery_calls: int = 0
    fail_jwks: bool = False
    fail_discovery: bool = False
    next_token_response: dict[str, Any] = field(default_factory=dict)
    token_exchange_payloads: list[dict[str, list[str]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.keys:
            priv, jwk = _rsa_keypair()
            jwk["kid"] = "key-1"
            self.keys["key-1"] = (priv, jwk)

    def add_key(self, kid: str) -> None:
        priv, jwk = _rsa_keypair()
        jwk["kid"] = kid
        self.keys[kid] = (priv, jwk)

    def jwks_payload(self) -> dict[str, Any]:
        return {"keys": [jwk for _, jwk in self.keys.values()]}

    def sign_jwt(
        self,
        claims: dict[str, Any],
        *,
        kid: str = "key-1",
        alg: str = "RS256",
        headers: dict[str, Any] | None = None,
        override_key: Any = None,
    ) -> str:
        priv, _ = self.keys[kid]
        signing_key = override_key if override_key is not None else priv
        hdr = {"kid": kid, **(headers or {})}
        return jwt.encode(claims, signing_key, algorithm=alg, headers=hdr)

    def build_access_claims(
        self,
        *,
        sub: str = "kc-user-001",
        username: str = "alice",
        email: str = "alice@agentforge.test",
        email_verified: bool = True,
        roles: list[str] | None = None,
        aud: Any = TEST_AUDIENCE,
        iss: str | None = None,
        azp: str | None = TEST_CLIENT_ID,
        typ: str | None = "Bearer",
        exp_offset: int = 300,
        nbf_offset: int | None = 0,
        iat_offset: int | None = 0,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": iss if iss is not None else self.issuer,
            "sub": sub,
            "preferred_username": username,
            "name": f"User {username}",
            "email": email,
            "email_verified": email_verified,
            "realm_access": {"roles": roles if roles is not None else ["user"]},
        }
        if aud is not None:
            payload["aud"] = aud
        if exp_offset is not None:
            payload["exp"] = now + exp_offset
        if nbf_offset is not None:
            payload["nbf"] = now + nbf_offset
        if iat_offset is not None:
            payload["iat"] = now + iat_offset
        if azp is not None:
            payload["azp"] = azp
        if typ is not None:
            payload["typ"] = typ
        if extra:
            payload.update(extra)
        return payload

    def async_client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/.well-known/openid-configuration"):
                self.discovery_calls += 1
                if self.fail_discovery:
                    return httpx.Response(503, json={"error": "unavailable"})
                return httpx.Response(
                    200,
                    json={
                        "issuer": self.issuer,
                        "jwks_uri": f"{self.issuer}/protocol/openid-connect/certs",
                        "authorization_endpoint": (
                            f"{self.issuer}/protocol/openid-connect/auth"
                        ),
                        "token_endpoint": (
                            f"{self.issuer}/protocol/openid-connect/token"
                        ),
                        "end_session_endpoint": (
                            f"{self.issuer}/protocol/openid-connect/logout"
                        ),
                    },
                )
            if path.endswith("/protocol/openid-connect/certs"):
                self.jwks_calls += 1
                if self.fail_jwks:
                    return httpx.Response(503, json={"error": "jwks_down"})
                return httpx.Response(200, json=self.jwks_payload())
            if path.endswith("/protocol/openid-connect/token"):
                if request.content:
                    self.token_exchange_payloads.append(
                        parse_qs(request.content.decode("utf-8"))
                    )
                return httpx.Response(200, json=self.next_token_response)
            return httpx.Response(404, json={"error": "not_found"})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _make_provider(
    idp: MockKeycloakIdp,
    tmp_path: Path,
    *,
    db_name: str = "oidc_test.db",
    cache_ttl: int = 300,
    min_refresh: int = 15,
    require_email_verified: bool = True,
    auto_provision: bool = True,
) -> ProductionIdentityProvider:
    db_path = tmp_path / db_name
    vault = SqliteArtifactVault(db_path=db_path)
    store = SqliteIdentityStore(db_path=db_path, vault=vault)
    return ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID, TEST_AUDIENCE],
        jwks_cache_ttl_seconds=cache_ttl,
        jwks_refresh_min_interval_seconds=min_refresh,
        http_timeout_seconds=2.0,
        clock_skew_seconds=5,
        require_https=True,
        require_email_verified=require_email_verified,
        auto_provision_users=auto_provision,
        http_client=idp.async_client(),
        identity_store=store,
    )


# ==============================================================================
# PHASE 2: JWT VALIDATION & JWKS TESTS
# ==============================================================================


@pytest.mark.anyio
async def test_oidc_jwt_validation_matrix(tmp_path: Path) -> None:
    """Verify valid access tokens pass and all invalid token variants fail closed."""
    idp = MockKeycloakIdp()
    provider = _make_provider(idp, tmp_path)

    # 1. Valid access token
    valid_token = idp.sign_jwt(
        idp.build_access_claims(sub="alice-1", roles=["approver"])
    )
    identity = await provider.authenticate(valid_token)
    assert identity.is_authenticated is True
    assert identity.auth_provider == "keycloak"
    assert ApprovalRole.APPROVER in identity.roles
    assert idp.jwks_calls == 1

    # Cached JWKS avoids re-fetching on subsequent requests
    identity2 = await provider.authenticate(valid_token)
    assert identity2.actor_id == identity.actor_id
    assert idp.jwks_calls == 1

    # 2. Invalid signature (signed with foreign key)
    foreign_priv, _ = _rsa_keypair()
    bad_sig = idp.sign_jwt(idp.build_access_claims(), override_key=foreign_priv)
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(bad_sig)

    # 3. Expired token
    expired = idp.sign_jwt(idp.build_access_claims(exp_offset=-60))
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(expired)

    # 4. Wrong issuer
    wrong_iss = idp.sign_jwt(
        idp.build_access_claims(iss="https://evil.example.test/realms/agentforge")
    )
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(wrong_iss)

    # 5. Wrong audience
    wrong_aud = idp.sign_jwt(idp.build_access_claims(aud="some-other-service"))
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(wrong_aud)

    # 6. Missing subject
    no_sub_claims = idp.build_access_claims()
    no_sub_claims["sub"] = "   "
    no_sub = idp.sign_jwt(no_sub_claims)
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(no_sub)

    # 7. Missing expiration
    no_exp = idp.sign_jwt(idp.build_access_claims(exp_offset=None))  # type: ignore[arg-type]
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(no_exp)

    # 8. Invalid not-before (future nbf) & far-future iat
    future_nbf = idp.sign_jwt(idp.build_access_claims(nbf_offset=120))
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(future_nbf)

    future_iat = idp.sign_jwt(idp.build_access_claims(iat_offset=120))
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(future_iat)

    # 9. Disallowed / algorithm substitution (HS256)
    hs_token = jwt.encode(
        idp.build_access_claims(),
        "shared-secret-key-attempt-32-bytes!",
        algorithm="HS256",
        headers={"kid": "key-1"},
    )
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(hs_token)

    # 10. Unsigned token (alg=none)
    none_hdr = (
        base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    )
    none_body = (
        base64.urlsafe_b64encode(json.dumps(idp.build_access_claims()).encode("utf-8"))
        .rstrip(b"=")
        .decode()
    )
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(f"{none_hdr}.{none_body}.")

    # 11. ID token presented as API access token (typ=ID, id+jwt header, nonce, at_hash)
    id_tok_typ = idp.sign_jwt(idp.build_access_claims(typ="ID"))
    with pytest.raises(IdentityVerificationError, match="access token"):
        await provider.authenticate(id_tok_typ)

    id_tok_hdr = idp.sign_jwt(idp.build_access_claims(), headers={"typ": "id+jwt"})
    with pytest.raises(IdentityVerificationError, match="ID tokens"):
        await provider.authenticate(id_tok_hdr)

    id_tok_nonce = idp.sign_jwt(
        idp.build_access_claims(extra={"nonce": "n-123", "at_hash": "abc"})
    )
    with pytest.raises(IdentityVerificationError, match="ID token claims"):
        await provider.authenticate(id_tok_nonce)

    # 12. Malformed token & disallowed azp
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate("not.a.valid.jwt.string")

    wrong_azp = idp.sign_jwt(idp.build_access_claims(azp="untrusted-client"))
    with pytest.raises(IdentityVerificationError):
        await provider.authenticate(wrong_azp)


@pytest.mark.anyio
async def test_jwks_key_rotation_rate_limit_and_outage(tmp_path: Path) -> None:
    """Verify key rotation refresh, cooldown rate-limiting, and JWKS outage audit."""
    idp = MockKeycloakIdp()
    provider = _make_provider(idp, tmp_path, min_refresh=60)

    # Initial token warms cache
    t1 = idp.sign_jwt(idp.build_access_claims(sub="u1"), kid="key-1")
    await provider.authenticate(t1)
    assert idp.jwks_calls == 1

    # Rotate keys after resetting refresh cooldown timer cleanly for test
    idp.add_key("key-2")
    provider.oidc_client._last_refresh_attempt_at = 0.0
    t2 = idp.sign_jwt(idp.build_access_claims(sub="u2"), kid="key-2")
    authed2 = await provider.authenticate(t2)
    assert authed2.is_authenticated is True
    assert idp.jwks_calls == 2

    # Repeated unknown kid immediately afterwards does NOT flood JWKS endpoint
    for _ in range(5):
        bogus = idp.sign_jwt(
            idp.build_access_claims(sub="u2"),
            kid="key-2",
            headers={"kid": "unknown-kid-spam"},
        )
        with pytest.raises(IdentityVerificationError):
            await provider.authenticate(bogus)
    assert idp.jwks_calls == 2  # Cooldown blocked excessive refresh burst

    # Outage during refresh fails closed and writes idp_outage audit event
    idp.fail_jwks = True
    idp.fail_discovery = True
    provider_down = _make_provider(idp, tmp_path, db_name="outage.db")
    with pytest.raises(IdentityVerificationError):
        await provider_down.authenticate(t1)
    events = provider_down.identity_store.list_audit_events(event_type="idp_outage")
    assert len(events) == 1
    assert t1 not in json.dumps(events[0].model_dump())


# ==============================================================================
# PHASE 3: IDENTITY MAPPING, MIGRATIONS, LINKING, & DISABLEMENT
# ==============================================================================


@pytest.mark.anyio
async def test_identity_mapping_cross_issuer_email_change_and_unverified(
    tmp_path: Path,
) -> None:
    """Verify (issuer, subject) stability, cross-issuer isolation, and no merge."""
    idp_a = MockKeycloakIdp(issuer="https://idp-a.example.test/realms/agentforge")
    idp_b = MockKeycloakIdp(issuer="https://idp-b.example.test/realms/agentforge")
    db_path = tmp_path / "identity_map.db"
    vault = SqliteArtifactVault(db_path=db_path)
    store = SqliteIdentityStore(db_path=db_path, vault=vault)

    # Pre-existing legacy internal user with email alice@corp.example
    store.ensure_user(
        actor_id="legacy_alice",
        username="alice_legacy",
        display_name="Legacy Alice",
        email="alice@corp.example",
        email_verified=True,
        roles=[ApprovalRole.APPROVER],
        repository_permissions={"org/repo": [RepositoryPermission.APPROVE.value]},
        is_legacy=True,
    )

    prov_a = ProductionIdentityProvider(
        issuer_url=idp_a.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp_a.async_client(),
        identity_store=store,
    )
    prov_b = ProductionIdentityProvider(
        issuer_url=idp_b.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp_b.async_client(),
        identity_store=store,
    )

    # Same email as legacy_alice must NEVER auto-merge!
    tok_a1 = idp_a.sign_jwt(
        idp_a.build_access_claims(sub="shared-sub", email="alice@corp.example")
    )
    id_a1 = await prov_a.authenticate(tok_a1)
    assert id_a1.actor_id != "legacy_alice"
    assert id_a1.repository_permissions == {}  # Least privilege!

    # Same (issuer_a, shared-sub) after email change maps to SAME internal actor_id
    tok_a2 = idp_a.sign_jwt(
        idp_a.build_access_claims(sub="shared-sub", email="alice.new@corp.example")
    )
    id_a2 = await prov_a.authenticate(tok_a2)
    assert id_a2.actor_id == id_a1.actor_id
    assert id_a2.email == "alice.new@corp.example"

    # Cross-issuer separation: same sub on idp_b maps to a DIFFERENT internal actor_id
    tok_b1 = idp_b.sign_jwt(
        idp_b.build_access_claims(sub="shared-sub", email="alice@corp.example")
    )
    id_b1 = await prov_b.authenticate(tok_b1)
    assert id_b1.actor_id != id_a1.actor_id
    assert id_b1.actor_id != "legacy_alice"

    # Unverified email rejected cleanly
    unverified_tok = idp_a.sign_jwt(
        idp_a.build_access_claims(sub="unverified-sub", email_verified=False)
    )
    with pytest.raises(IdentityVerificationError, match="verified email"):
        await prov_a.authenticate(unverified_tok)


@pytest.mark.anyio
async def test_account_linking_legacy_preservation_disablement_and_migrations(
    tmp_path: Path,
) -> None:
    """Test explicit account linking, duplicate rejection, disablement, and rollback."""
    db_path = tmp_path / "linking.db"
    store = SqliteIdentityStore(db_path=db_path)
    assert store.get_schema_version() == IDENTITY_SCHEMA_LATEST_VERSION

    # Legacy user preserved
    legacy = store.ensure_user(
        actor_id="lead_approver",
        username="lead_approver",
        display_name="Lead Approver",
        email="lead@corp.example",
        email_verified=True,
        roles=[ApprovalRole.APPROVER],
        repository_permissions={"org/repo": [RepositoryPermission.APPROVE.value]},
        is_legacy=True,
    )
    assert legacy.actor_id == "lead_approver"

    admin_actor = UserIdentity(
        actor_id="sys_admin",
        username="sys_admin",
        display_name="Admin",
        roles=[ApprovalRole.ADMIN],
        auth_provider="keycloak",
    )
    non_admin = UserIdentity(
        actor_id="regular_u",
        username="regular",
        display_name="Regular",
        roles=[ApprovalRole.REQUESTER],
        auth_provider="keycloak",
    )

    # Non-admin cannot link external identity
    with pytest.raises(UnauthorizedApproverError):
        store.link_external_identity(
            non_admin,
            target_actor_id="lead_approver",
            issuer=TEST_ISSUER,
            subject="kc-lead-99",
            email_verified=True,
        )

    # Unverified external identity cannot be linked
    with pytest.raises(IdentityVerificationError):
        store.link_external_identity(
            admin_actor,
            target_actor_id="lead_approver",
            issuer=TEST_ISSUER,
            subject="kc-lead-99",
            email_verified=False,
        )

    # Authorized admin links (issuer, subject) -> legacy lead_approver
    link = store.link_external_identity(
        admin_actor,
        target_actor_id="lead_approver",
        issuer=TEST_ISSUER,
        subject="kc-lead-99",
        email="lead@corp.example",
        email_verified=True,
    )
    assert link.actor_id == "lead_approver"

    # Duplicate active link rejected (prevents takeover)
    store.ensure_user(
        actor_id="attacker",
        username="att",
        display_name="Attacker",
        email_verified=True,
    )
    with pytest.raises(ApprovalValidationError, match="already actively linked"):
        store.link_external_identity(
            admin_actor,
            target_actor_id="attacker",
            issuer=TEST_ISSUER,
            subject="kc-lead-99",
            email_verified=True,
        )

    # Authenticate via Keycloak resolves to preserved legacy actor_id + repo perms
    idp = MockKeycloakIdp()
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=store,
    )
    tok = idp.sign_jwt(idp.build_access_claims(sub="kc-lead-99", roles=["approver"]))
    resolved = await provider.authenticate(tok)
    assert resolved.actor_id == "lead_approver"
    assert resolved.has_repo_permission("org/repo", RepositoryPermission.APPROVE)

    # Persisted across store re-open on disk
    reopened = SqliteIdentityStore(db_path=db_path)
    assert reopened.get_user("lead_approver") is not None
    assert (
        reopened.get_external_link(issuer=TEST_ISSUER, subject="kc-lead-99") is not None
    )

    # Disable user invalidates auth + sessions & logs audit
    reopened.create_bff_session(
        session_token="sess-secret-1",  # noqa: S106
        actor_id="lead_approver",
        issuer=TEST_ISSUER,
        subject="kc-lead-99",
        username="lead_approver",
        display_name="Lead",
        email="lead@corp.example",
        roles=[ApprovalRole.APPROVER],
        csrf_token="csrf-1",  # noqa: S106
    )
    reopened.disable_user(
        admin_actor, target_actor_id="lead_approver", reason="Offboarded"
    )
    assert reopened.get_bff_session("sess-secret-1") is None
    with pytest.raises(IdentityVerificationError, match="disabled"):
        await provider.authenticate(tok)

    # Audit table is append-only (SQLite triggers block tampering)
    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("UPDATE identity_audit_events SET reason = 'tampered'")
    finally:
        conn.close()

    # Migration rollback & forward test on clean isolated DB
    mig_store = SqliteIdentityStore(db_path=tmp_path / "mig.db", target_version=1)
    assert mig_store.get_schema_version() == 1
    assert mig_store.migrate_to(2) == 2
    assert mig_store.migrate_to(3) == 3
    assert mig_store.migrate_to(2) == 2
    assert mig_store.migrate_to(1) == 1
    assert mig_store.migrate_to(0) == 0


# ==============================================================================
# PHASE 4 & REGRESSION: RBAC, LEAST PRIVILEGE, AND INVARIANT PRESERVATION
# ==============================================================================


@pytest.mark.anyio
async def test_keycloak_role_mapping_and_invariant_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove Keycloak roles cannot escalate privileges or bypass release invariants."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "rbac.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    # 1. Unknown roles & arbitrary groups grant NO permissions
    tok_groups = idp.sign_jwt(
        idp.build_access_claims(
            sub="kc-unknown",
            roles=["unknown_superrole"],
            extra={"groups": ["/admins", "release-gods"]},
        )
    )
    u_unknown = await provider.authenticate(tok_groups)
    assert u_unknown.roles == []
    assert u_unknown.repository_permissions == {}

    # Missing realm_access claim fails safely with empty roles
    no_role_claims = idp.build_access_claims(sub="kc-noroles")
    del no_role_claims["realm_access"]
    u_noroles = await provider.authenticate(idp.sign_jwt(no_role_claims))
    assert u_noroles.roles == []

    # 2. Keycloak administrator has NO automatic release authority and NO repo bypass
    tok_admin = idp.sign_jwt(
        idp.build_access_claims(sub="kc-admin", roles=["administrator"])
    )
    kc_admin = await provider.authenticate(tok_admin)
    assert ApprovalRole.ADMIN in kc_admin.roles
    assert kc_admin.has_role(ApprovalRole.RELEASE_OPERATOR) is False
    assert (
        kc_admin.has_repo_permission("org/protected", RepositoryPermission.READ)
        is False
    )

    # Store verified patch in vault & create approved request using authorized actors
    patch = "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"
    patch_hash = hashlib.sha256(patch.encode("utf-8")).hexdigest()
    art = vault.store_patch_artifact(
        repository_id="org/protected",
        candidate_id="rc-kc-1",
        patch_content=patch,
        evidence={
            "plan": {"plan_id": "p1", "files_to_modify": [{"path": "src/a.py"}]},
            "generation_result": {
                "generation_id": "g1",
                "status": "validated",
                "changes": [{"path": "src/a.py", "change_type": "modify"}],
            },
            "authorized_files": ["src/a.py"],
            "plan_id": "p1",
            "generation_id": "g1",
        },
        owner_id="req_user",
        allowed_readers=["appr_user", "op_user"],
    )

    # Provision authorized actors for org/protected
    req_tok = idp.sign_jwt(idp.build_access_claims(sub="kc-req", roles=["user"]))
    appr_tok = idp.sign_jwt(idp.build_access_claims(sub="kc-appr", roles=["approver"]))
    op_tok = idp.sign_jwt(idp.build_access_claims(sub="kc-op", roles=["operator"]))

    req_actor = await provider.authenticate(req_tok)
    appr_actor = await provider.authenticate(appr_tok)
    op_actor = await provider.authenticate(op_tok)

    # Before granting explicit repo permissions, request/vault/approve/release ALL fail!
    with pytest.raises(RepositoryPermissionError):
        vault.get_artifact(
            repository_id="org/protected",
            artifact_id=art.artifact_id,
            actor=kc_admin,  # Keycloak admin cannot bypass vault ACL!
        )

    id_store.grant_repository_permission(
        authorizing_actor=kc_admin,
        target_actor_id=req_actor.actor_id,
        repository_id="org/protected",
        permission="write",
    )
    id_store.grant_repository_permission(
        authorizing_actor=kc_admin,
        target_actor_id=appr_actor.actor_id,
        repository_id="org/protected",
        permission="approve",
    )
    id_store.grant_repository_permission(
        authorizing_actor=kc_admin,
        target_actor_id=op_actor.actor_id,
        repository_id="org/protected",
        permission="release",
    )

    # Re-authenticate after ACL grants
    req_actor = await provider.authenticate(req_tok)
    appr_actor = await provider.authenticate(appr_tok)
    op_actor = await provider.authenticate(op_tok)

    appr_req = svc.create_approval_request(
        actor=req_actor,
        repository_id="org/protected",
        release_candidate_id="rc-kc-1",
        artifact_binding=ArtifactBinding(
            patch_hash=patch_hash,
            plan_id="p1",
            review_id="r1",
            review_hash="c" * 64,
            artifact_id=art.artifact_id,
            artifact_version=art.artifact_version,
            evidence_digest=art.evidence_digest,
        ),
    )

    # Unapproved candidate cannot release even by authorized operator or admin
    with pytest.raises(ReleaseAuthorizationError):
        await svc.execute_release(actor=op_actor, approval_id=appr_req.approval_id)
    with pytest.raises(ReleaseAuthorizationError):
        await svc.execute_release(actor=kc_admin, approval_id=appr_req.approval_id)

    # Separation of duties: requester cannot approve own request
    with pytest.raises(SeparationOfDutiesError):
        svc.auth_engine.enforce_can_decide(
            req_actor, appr_req, DecisionOutcome.APPROVED
        )

    # Approver approves exact patch hash
    svc.submit_decision(
        actor=appr_actor,
        approval_id=appr_req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="Verified",
        current_patch_hash=patch_hash,
        current_review_hash="c" * 64,
    )

    # Keycloak administrator STILL lacks release authority on approved request
    with pytest.raises(ReleaseAuthorizationError):
        await svc.execute_release(actor=kc_admin, approval_id=appr_req.approval_id)

    # Patch tampering rejected even by valid release operator
    with pytest.raises(ArtifactMismatchError):
        await svc.execute_release(
            actor=op_actor,
            approval_id=appr_req.approval_id,
            patch_content=patch.replace("x=2", "x=999"),
        )

    # Authorized operator executes controlled release; never auto-merges
    rec = await svc.execute_release(actor=op_actor, approval_id=appr_req.approval_id)
    assert rec.pull_request is not None
    assert rec.pull_request.is_merged is False
    assert settings.AUTO_MERGE_ALLOWED is False
    assert settings.HOST_EXECUTION_FALLBACK_ALLOWED is False

    # Orchestration _resolve_actor fails closed when OIDC is enabled
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    with pytest.raises(IdentityVerificationError):
        await _resolve_actor(
            provider,
            actor_id="nonexistent_system_user",
            default_role=ApprovalRole.REQUESTER,
            display_name="Op",
            repository_id="org/protected",
        )


# ==============================================================================
# PHASE 5: FASTAPI BFF OIDC FLOW, CSRF, OPEN REDIRECTS, & API PROTECTION
# ==============================================================================


def test_bff_oidc_pkce_callback_session_logout_and_csrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test complete FastAPI BFF PKCE S256 login, callback, /me, CSRF, and logout."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "bff_api.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "API_KEY", SecretStr("gw-secret-key"))

    client = TestClient(app)

    # 1. Open redirect attempts blocked
    for unsafe_next in (
        "https://evil.example/steal",
        "//evil.example/steal",
        "/\\evil.example",
        "/approvals/../admin",
    ):
        r_bad = client.get(
            "/api/v1/auth/login",
            params={"next": unsafe_next},
            follow_redirects=False,
        )
        assert r_bad.status_code == 400

    # 2. Protected routes reject unauthenticated requests with 401
    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.get("/api/v1/workflows").status_code == 401
    assert client.get("/api/v1/approval/requests").status_code == 401

    # 3. Login sets HttpOnly state cookie + PKCE S256 params
    login_resp = client.get(
        "/api/v1/auth/login",
        params={"next": "/approvals"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    loc = urlparse(login_resp.headers["location"])
    qs = parse_qs(loc.query)
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["response_type"] == ["code"]
    assert qs["client_id"] == [TEST_CLIENT_ID]
    state = qs["state"][0]
    nonce = qs["nonce"][0]

    # Login CSRF without state cookie is rejected (separate uncookied client)
    anon_client = TestClient(app)
    csrf_cb = anon_client.get(
        "/api/v1/auth/callback",
        params={"code": "auth-code-1", "state": state},
        follow_redirects=False,
    )
    assert csrf_cb.status_code == 401

    # 4. Prepare token response & complete valid callback
    access_tok = idp.sign_jwt(idp.build_access_claims(sub="bff-user-1", roles=["user"]))
    id_tok = idp.sign_jwt(
        {
            "iss": idp.issuer,
            "sub": "bff-user-1",
            "aud": TEST_CLIENT_ID,
            "nonce": nonce,
            "exp": int(time.time()) + 300,
            "iat": int(time.time()),
        }
    )
    idp.next_token_response = {
        "access_token": access_tok,
        "id_token": id_tok,
        "token_type": "Bearer",
    }

    cb_resp = client.get(
        "/api/v1/auth/callback",
        params={"code": "auth-code-1", "state": state},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "/approvals"
    # Raw tokens NEVER appear in callback body or cookies
    assert access_tok not in cb_resp.text
    assert id_tok not in cb_resp.text
    assert settings.BFF_COOKIE_NAME in client.cookies
    assert settings.BFF_CSRF_COOKIE_NAME in client.cookies
    assert client.cookies[settings.BFF_COOKIE_NAME] != access_tok

    # State replay is rejected
    replay_cb = client.get(
        "/api/v1/auth/callback",
        params={"code": "auth-code-1", "state": state},
        follow_redirects=False,
    )
    assert replay_cb.status_code == 401

    # 5. BFF session accesses /api/v1/auth/me & /api/v1/workflows without tokens in JS
    me_resp = client.get("/api/v1/auth/me")
    assert me_resp.status_code == 200
    me_data = me_resp.json()
    assert me_data["authenticated"] is True
    assert me_data["auth_provider"] == "keycloak"
    assert "access_token" not in me_data
    assert client.get("/api/v1/workflows").status_code == 200

    # Caller-supplied spoofing headers/query params are rejected cleanly
    assert (
        client.get(
            "/api/v1/approval/requests",
            params={"actor_token": "admin_user"},
            headers={"X-User-ID": "admin_user"},
        ).status_code
        == 200  # Authenticated as bff-user-1 (empty repo list), NOT admin_user!
    )
    assert client.get("/api/v1/approval/requests").json() == []

    # 6. Logout without CSRF header rejected; with CSRF header invalidates session
    assert client.post("/api/v1/auth/logout").status_code == 403
    csrf_val = client.cookies[settings.BFF_CSRF_COOKIE_NAME]
    logout_resp = client.post(
        "/api/v1/auth/logout",
        headers={"X-CSRF-Token": csrf_val},
    )
    assert logout_resp.status_code == 200
    assert logout_resp.json()["logged_out"] is True
    assert logout_resp.json()["oidc_logout_url"].startswith(idp.issuer)

    # Session is invalid after logout
    assert client.get("/api/v1/auth/me").status_code == 401


def test_oidc_config_validation_and_broker_auth_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify OIDC settings fail closed in production and broker auth stays intact."""
    bad_prod = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        API_KEY_AUTH_ENABLED=True,
        API_KEY=SecretStr("prod-api-key"),
        CORS_ORIGINS=["https://app.example.com"],
        OIDC_ENABLED=True,
        OIDC_ISSUER_URL="http://keycloak.local/realms/agentforge",
        OIDC_ALLOW_INSECURE_HTTP=True,
        BFF_COOKIE_SECURE=False,
    )
    errors = bad_prod.validate_configuration()
    assert any("HTTPS in production" in e for e in errors)
    assert any("OIDC_ALLOW_INSECURE_HTTP cannot be enabled" in e for e in errors)
    assert any("BFF_COOKIE_SECURE must be true" in e for e in errors)

    # Broker authentication invariant remains mandatory
    monkeypatch.setattr(
        settings, "EXECUTION_BROKER_AUTH_TOKEN", SecretStr("broker-secret-xyz")
    )
    verify_broker_auth(
        authorization="Bearer broker-secret-xyz",
        x_broker_token=None,
    )
    with pytest.raises(HTTPException):
        verify_broker_auth(authorization=None, x_broker_token=None)


def test_admin_identity_api_and_bearer_approval_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify HTTP identity-linking/disablement APIs and Bearer JWT approval flows."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "admin_api.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    id_store.ensure_user(
        actor_id="legacy_req_1",
        username="legacy_req",
        display_name="Legacy Requester",
        email="legacy@agentforge.test",
        email_verified=True,
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"org/repo": [RepositoryPermission.WRITE.value]},
        is_legacy=True,
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "API_KEY", SecretStr("gw-secret-key"))

    client = TestClient(app)

    admin_tok = idp.sign_jwt(
        idp.build_access_claims(sub="kc-admin-api", roles=["administrator"])
    )
    user_tok = idp.sign_jwt(idp.build_access_claims(sub="kc-user-api", roles=["user"]))

    # Non-admin denied (403); unauth rejected (401)
    link_body = {
        "target_actor_id": "legacy_req_1",
        "issuer": idp.issuer,
        "subject": "kc-legacy-sub",
        "email": "legacy@agentforge.test",
        "email_verified": True,
    }
    assert (
        client.post("/api/v1/auth/identities/link", json=link_body).status_code == 401
    )
    assert (
        client.post(
            "/api/v1/auth/identities/link",
            json=link_body,
            headers={"Authorization": f"Bearer {user_tok}"},
        ).status_code
        == 403
    )

    # Admin links legacy_req_1 and verifies unlinking + disablement
    ok_link = client.post(
        "/api/v1/auth/identities/link",
        json=link_body,
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert ok_link.status_code == 200
    assert ok_link.json()["actor_id"] == "legacy_req_1"

    # Bearer-only request authenticates as legacy_req_1 via API
    legacy_tok = idp.sign_jwt(
        idp.build_access_claims(sub="kc-legacy-sub", roles=["user"])
    )
    me_legacy = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {legacy_tok}"},
    )
    assert me_legacy.status_code == 200
    assert me_legacy.json()["actor_id"] == "legacy_req_1"

    # API key alone cannot read approval routes (401)
    assert (
        client.get(
            "/api/v1/approval/requests",
            headers={"X-API-Key": "gw-secret-key"},
        ).status_code
        == 401
    )

    # Admin grants read ACL then disables account; token rejected after disablement
    perm_resp = client.post(
        "/api/v1/auth/users/legacy_req_1/permissions",
        json={"repository_id": "org/repo", "permission": "read"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert perm_resp.status_code == 200

    dis_resp = client.post(
        "/api/v1/auth/users/legacy_req_1/disable",
        json={"reason": "Compromised laptop"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert dis_resp.status_code == 200
    assert dis_resp.json()["is_disabled"] is True

    assert (
        client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {legacy_tok}"},
        ).status_code
        == 401
    )


# ==============================================================================
# SECURITY REMEDIATION REGRESSION TESTS (AUDIT FINDINGS M1, M2, L1, L2, L3, I2)
# ==============================================================================


@pytest.mark.anyio
async def test_keycloak_repository_write_authorization_and_zero_persistence_on_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEDIUM-1: Keycloak users require explicit repository WRITE to create requests."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "m1_repo_write.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)

    client = TestClient(app)

    req_tok = idp.sign_jwt(idp.build_access_claims(sub="kc-m1-req", roles=["user"]))
    admin_tok = idp.sign_jwt(
        idp.build_access_claims(sub="kc-m1-admin", roles=["administrator"])
    )
    writer_tok = idp.sign_jwt(
        idp.build_access_claims(sub="kc-m1-writer", roles=["user"])
    )

    req_actor = await provider.authenticate(req_tok)
    admin_actor = await provider.authenticate(admin_tok)
    writer_actor = await provider.authenticate(writer_tok)

    # Give admin only READ on repo-a (not WRITE) and give writer WRITE only on repo-a
    id_store.grant_repository_permission(
        authorizing_actor=admin_actor,
        target_actor_id=admin_actor.actor_id,
        repository_id="org/repo-a",
        permission="read",
    )
    id_store.grant_repository_permission(
        authorizing_actor=admin_actor,
        target_actor_id=writer_actor.actor_id,
        repository_id="org/repo-a",
        permission="write",
    )

    patch = "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"
    patch_hash = hashlib.sha256(patch.encode("utf-8")).hexdigest()
    payload_a = {
        "repository_id": "org/repo-a",
        "release_candidate_id": "rc-m1-a",
        "actor_token": "",
        "artifact_binding": {
            "patch_hash": patch_hash,
            "plan_id": "p1",
            "review_id": "r1",
            "review_hash": "d" * 64,
        },
        "plan_id": "p1",
        "review_id": "r1",
    }
    payload_b = {
        **payload_a,
        "repository_id": "org/repo-b",
        "release_candidate_id": "rc-m1-b",
    }

    # A. Keycloak user with REQUESTER role and no repo permissions -> 403
    assert (
        client.post(
            "/api/v1/approval/requests",
            json=payload_a,
            headers={"Authorization": f"Bearer {req_tok}"},
        ).status_code
        == 403
    )

    # B. Keycloak ADMIN with no WRITE grant -> 403
    assert (
        client.post(
            "/api/v1/approval/requests",
            json=payload_a,
            headers={"Authorization": f"Bearer {admin_tok}"},
        ).status_code
        == 403
    )

    # D. Keycloak user with WRITE on repo-a cannot create request for repo-b -> 403
    assert (
        client.post(
            "/api/v1/approval/requests",
            json=payload_b,
            headers={"Authorization": f"Bearer {writer_tok}"},
        ).status_code
        == 403
    )

    # E. Rejected requests created ZERO approval requests or approval audit events
    assert gov_store.list_requests() == []
    conn = sqlite3.connect(db_path)
    try:
        appr_audit_count = conn.execute(
            "SELECT COUNT(*) FROM approval_audit_events"
        ).fetchone()[0]
        assert int(appr_audit_count) == 0
    finally:
        conn.close()

    # Unknown permission strings cannot authorize WRITE
    unknown_perm_actor = UserIdentity(
        actor_id=req_actor.actor_id,
        username="req",
        display_name="Req",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"org/repo-a": ["unknown_write_perm"]},
        auth_provider="keycloak",
    )
    with pytest.raises(RepositoryPermissionError):
        svc.create_approval_request(
            actor=unknown_perm_actor,
            repository_id="org/repo-a",
            release_candidate_id="rc-m1-unknown",
            artifact_binding=ArtifactBinding(
                patch_hash=patch_hash,
                plan_id="p1",
                review_id="r1",
                review_hash="d" * 64,
            ),
        )

    # C. Keycloak user with explicit WRITE on org/repo-a succeeds (201)
    ok_resp = client.post(
        "/api/v1/approval/requests",
        json=payload_a,
        headers={"Authorization": f"Bearer {writer_tok}"},
    )
    assert ok_resp.status_code == 201
    assert ok_resp.json()["repository_id"] == "org/repo-a"


@pytest.mark.anyio
async def test_bff_session_revocation_on_unlink_and_multi_identity_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEDIUM-2: Unlinking revokes sessions for that identity only."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "m2_unlink.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)

    admin = id_store.ensure_user(
        actor_id="admin_m2",
        username="admin_m2",
        display_name="Admin M2",
        roles=[ApprovalRole.ADMIN],
        email_verified=True,
    )
    admin_identity = UserIdentity(
        actor_id=admin.actor_id,
        username="admin_m2",
        display_name="Admin M2",
        roles=[ApprovalRole.ADMIN],
        auth_provider="keycloak",
    )
    multi = id_store.ensure_user(
        actor_id="multi_actor",
        username="multi_actor",
        display_name="Multi Actor",
        email="multi@agentforge.test",
        email_verified=True,
    )
    other = id_store.ensure_user(
        actor_id="other_actor",
        username="other_actor",
        display_name="Other Actor",
        email="other@agentforge.test",
        email_verified=True,
    )

    iss_a = idp.issuer
    iss_b = "https://idp-b.example.test/realms/agentforge"
    id_store.link_external_identity(
        admin_identity,
        target_actor_id=multi.actor_id,
        issuer=iss_a,
        subject="sub-a",
        email_verified=True,
    )
    id_store.link_external_identity(
        admin_identity,
        target_actor_id=multi.actor_id,
        issuer=iss_b,
        subject="sub-b",
        email_verified=True,
    )
    id_store.link_external_identity(
        admin_identity,
        target_actor_id=other.actor_id,
        issuer=iss_a,
        subject="sub-other",
        email_verified=True,
    )

    id_store.create_bff_session(
        session_token="tok-a",  # noqa: S106
        actor_id=multi.actor_id,
        issuer=iss_a,
        subject="sub-a",
        username="multi_actor",
        display_name="Multi Actor",
        email="multi@agentforge.test",
        roles=[ApprovalRole.REQUESTER],
        csrf_token="csrf-a",  # noqa: S106
    )
    id_store.create_bff_session(
        session_token="tok-b",  # noqa: S106
        actor_id=multi.actor_id,
        issuer=iss_b,
        subject="sub-b",
        username="multi_actor",
        display_name="Multi Actor",
        email="multi@agentforge.test",
        roles=[ApprovalRole.REQUESTER],
        csrf_token="csrf-b",  # noqa: S106
    )
    id_store.create_bff_session(
        session_token="tok-other",  # noqa: S106
        actor_id=other.actor_id,
        issuer=iss_a,
        subject="sub-other",
        username="other_actor",
        display_name="Other Actor",
        email="other@agentforge.test",
        roles=[ApprovalRole.REQUESTER],
        csrf_token="csrf-other",  # noqa: S106
    )

    client_a = TestClient(app, cookies={settings.BFF_COOKIE_NAME: "tok-a"})
    client_b = TestClient(app, cookies={settings.BFF_COOKIE_NAME: "tok-b"})
    assert client_a.get("/api/v1/auth/me").status_code == 200
    assert client_b.get("/api/v1/auth/me").status_code == 200

    # Unlink (iss_a, sub-a)
    id_store.unlink_external_identity(
        admin_identity, issuer=iss_a, subject="sub-a", reason="Key compromised"
    )

    # Unlinked identity session revoked (store, /auth/me, and protected APIs)
    assert id_store.get_bff_session("tok-a") is None
    assert client_a.get("/api/v1/auth/me").status_code == 401
    assert client_a.get("/api/v1/workflows").status_code == 401

    # Unrelated active identity on same user & other user's session stay valid
    assert id_store.get_bff_session("tok-b") is not None
    assert client_b.get("/api/v1/auth/me").status_code == 200
    assert id_store.get_bff_session("tok-other") is not None


def test_concurrent_first_login_oidc_provisioning_atomic(tmp_path: Path) -> None:
    """LOW-1: Concurrent first-login provisioning across connections is safe."""
    db_path = tmp_path / "l1_concurrent.db"
    # Initialize schema beforehand
    SqliteIdentityStore(db_path=db_path)

    workers = 8
    barrier = threading.Barrier(workers)

    def _provision_once() -> str:
        store = SqliteIdentityStore(db_path=db_path)
        barrier.wait(timeout=10.0)
        rec = store.resolve_or_provision_oidc_identity(
            issuer=TEST_ISSUER,
            subject="concurrent-first-user",
            username="concurrent_user",
            display_name="Concurrent User",
            email="concurrent@agentforge.test",
            email_verified=True,
        )
        return rec.actor_id

    with ThreadPoolExecutor(max_workers=workers) as pool:
        actor_ids = list(pool.map(lambda _: _provision_once(), range(workers)))

    assert len(set(actor_ids)) == 1
    conn = sqlite3.connect(db_path)
    try:
        user_cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        link_cnt = conn.execute(
            "SELECT COUNT(*) FROM external_identities WHERE is_active = 1"
        ).fetchone()[0]
        assert int(user_cnt) == 1
        assert int(link_cnt) == 1
    finally:
        conn.close()


def test_trusted_public_oidc_url_validation_and_host_spoofing_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW-2: URL validation and Host-header spoofing immunity in BFF endpoints."""
    valid_prod = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        API_KEY_AUTH_ENABLED=True,
        API_KEY=SecretStr("prod-api-key"),
        CORS_ORIGINS=["https://app.example.com"],
        OIDC_ENABLED=True,
        OIDC_ISSUER_URL="https://sso.example.com/realms/agentforge",
        OIDC_AUDIENCE="agentforge-api",
        OIDC_WEB_CLIENT_SECRET=SecretStr("prod-bff-client-secret"),
        APP_PUBLIC_BASE_URL="https://app.example.com",
        OIDC_REDIRECT_URI="https://app.example.com/api/v1/auth/callback",
        OIDC_ALLOW_INSECURE_HTTP=False,
        BFF_COOKIE_SECURE=True,
    )
    assert valid_prod.validate_configuration() == []

    # Invalid URL variants in production must fail validation
    for bad_base, expected_err in [
        (None, "APP_PUBLIC_BASE_URL must be configured"),
        ("http://app.example.com", "APP_PUBLIC_BASE_URL must use HTTPS"),
        ("https://user:pass@app.example.com", "embedded credentials"),
        ("https://app.example.com/unexpected", "must not include a path component"),
    ]:
        bad = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            API_KEY_AUTH_ENABLED=True,
            API_KEY=SecretStr("prod-api-key"),
            CORS_ORIGINS=["https://app.example.com"],
            OIDC_ENABLED=True,
            OIDC_ISSUER_URL="https://sso.example.com/realms/agentforge",
            APP_PUBLIC_BASE_URL=bad_base,
            BFF_COOKIE_SECURE=True,
        )
        errs = bad.validate_configuration()
        assert any(expected_err in e for e in errs)

    # Runtime Host-header spoofing cannot poison login, callback, logout, or CSRF origin
    idp = MockKeycloakIdp()
    db_path = tmp_path / "l2_host_spoof.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "API_KEY", SecretStr("prod-api-key"))
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "APP_PUBLIC_BASE_URL", "https://app.agentforge.test")
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.agentforge.test"])

    client = TestClient(app)

    # Even with forged Host header, redirect_uri uses APP_PUBLIC_BASE_URL
    login_resp = client.get(
        "/api/v1/auth/login",
        params={"next": "/approvals"},
        headers={"Host": "evil.example"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    qs = parse_qs(urlparse(login_resp.headers["location"]).query)
    assert qs["redirect_uri"] == ["https://app.agentforge.test/api/v1/auth/callback"]

    nonce = qs["nonce"][0]
    state = qs["state"][0]
    access_tok = idp.sign_jwt(
        idp.build_access_claims(sub="host-user-1", roles=["user"])
    )
    id_tok = idp.sign_jwt(
        {
            "iss": idp.issuer,
            "sub": "host-user-1",
            "aud": TEST_CLIENT_ID,
            "nonce": nonce,
            "exp": int(time.time()) + 300,
            "iat": int(time.time()),
        }
    )
    idp.next_token_response = {
        "access_token": access_tok,
        "id_token": id_tok,
        "token_type": "Bearer",
    }

    cb_resp = client.get(
        "/api/v1/auth/callback",
        params={"code": "code-1", "state": state},
        headers={"Host": "evil.example"},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "/approvals"
    assert idp.token_exchange_payloads[-1]["redirect_uri"] == [
        "https://app.agentforge.test/api/v1/auth/callback"
    ]

    csrf_tok = cb_resp.cookies.get(settings.BFF_CSRF_COOKIE_NAME)
    assert csrf_tok is not None

    # Forged Origin/Host rejected by CSRF check
    bad_logout = client.post(
        "/api/v1/auth/logout",
        headers={
            "Host": "evil.example",
            "Origin": "https://evil.example",
            "X-CSRF-Token": csrf_tok,
        },
    )
    assert bad_logout.status_code == 403

    # Valid Origin succeeds and logout redirect URI still uses APP_PUBLIC_BASE_URL
    good_logout = client.post(
        "/api/v1/auth/logout",
        headers={
            "Host": "evil.example",
            "Origin": "https://app.agentforge.test",
            "X-CSRF-Token": csrf_tok,
        },
    )
    assert good_logout.status_code == 200
    logout_url = good_logout.json()["oidc_logout_url"]
    assert logout_url is not None
    logout_qs = parse_qs(urlparse(logout_url).query)
    assert logout_qs["post_logout_redirect_uri"] == ["https://app.agentforge.test/"]


def test_oidc_enforces_auth_nonprod_and_case_insensitive_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW-3 & INFO-2: OIDC enforces auth in non-prod & case-insensitive Bearer."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "l3_i2.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)

    assert settings.is_production is False
    assert settings.is_auth_enforced is True

    client = TestClient(app)

    # All protected routers fail closed (401) without auth even in non-production
    for path in (
        "/api/v1/workflows",
        "/api/v1/execution/reports",
        "/api/v1/planning",
        "/api/v1/generation",
        "/api/v1/debugging",
        "/api/v1/reviews",
        "/api/v1/issues",
        "/api/v1/repositories",
    ):
        assert client.get(path).status_code == 401

    # Public operational endpoints remain reachable
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/ready").status_code == 200
    assert client.get("/api/v1/version").status_code == 200
    assert client.get("/api/v1/metrics").status_code == 200

    # Valid JWT works across all Bearer casings
    tok = idp.sign_jwt(idp.build_access_claims(sub="case-user-1", roles=["user"]))
    for scheme in ("Bearer", "bearer", "BEARER", "BeArEr"):
        assert (
            client.get(
                "/api/v1/workflows", headers={"Authorization": f"{scheme} {tok}"}
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/auth/me", headers={"Authorization": f"{scheme} {tok}"}
            ).status_code
            == 200
        )

    # Malformed schemes remain rejected (401)
    for bad_hdr in ("Basic dXNlcjpwYXNz", "Bearer ", "Bearer", "Token abc"):
        assert (
            client.get(
                "/api/v1/workflows", headers={"Authorization": bad_hdr}
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/api/v1/auth/me", headers={"Authorization": bad_hdr}
            ).status_code
            == 401
        )


def test_keycloak_realm_configuration_security_and_scopes() -> None:
    """Verify deploy/keycloak/agentforge-realm.json security, sub scope & roles."""
    from backend.app.approval.oidc import KEYCLOAK_ROLE_MAPPING

    realm_path = Path("deploy/keycloak/agentforge-realm.json")
    realm_doc = json.loads(realm_path.read_text(encoding="utf-8"))

    assert realm_doc["realm"] == "agentforge"
    assert realm_doc["enabled"] is True
    # Production TLS enforcement must NEVER be disabled in committed realm config
    assert realm_doc["sslRequired"] == "external"
    assert "users" not in realm_doc

    defined_roles = {r["name"] for r in realm_doc["roles"]["realm"]}
    expected_roles = {
        "user",
        "requester",
        "reviewer",
        "approver",
        "operator",
        "administrator",
    }
    assert defined_roles == expected_roles
    assert expected_roles.issubset(set(KEYCLOAK_ROLE_MAPPING.keys()))
    # Default role assigned to newly created users must stay least-privilege 'user'
    assert realm_doc.get("defaultRoles") == ["user"]

    clients = {c["clientId"]: c for c in realm_doc["clients"]}
    web_c = clients["agentforge-web"]
    api_c = clients["agentforge-api"]

    assert web_c["publicClient"] is False
    assert web_c["bearerOnly"] is False
    assert web_c["standardFlowEnabled"] is True
    assert web_c["implicitFlowEnabled"] is False
    assert web_c["directAccessGrantsEnabled"] is False
    assert web_c["serviceAccountsEnabled"] is False
    assert web_c["fullScopeAllowed"] is False
    assert web_c["attributes"]["pkce.code.challenge.method"] == "S256"
    assert "secret" not in web_c

    assert web_c["redirectUris"] == [
        "http://localhost:8000/api/v1/auth/callback",
        "http://localhost:3000/api/v1/auth/callback",
        "http://localhost:3000/auth/callback",
    ]
    assert all("*" not in u for u in web_c["redirectUris"])
    # Restrict allowed web origins to exact local dev origins (never '*' or '+')
    assert web_c["webOrigins"] == [
        "http://localhost:8000",
        "http://localhost:3000",
    ]
    assert all("*" not in o and o != "+" for o in web_c["webOrigins"])
    post_logout_raw = web_c["attributes"]["post.logout.redirect.uris"]
    assert "*" not in post_logout_raw
    # Keycloak 26 parses multiple post.logout.redirect.uris using '##' delimiters.
    assert " " not in post_logout_raw
    assert post_logout_raw.split("##") == [
        "http://localhost:8000/",
        "http://localhost:8000/login",
        "http://localhost:3000/",
        "http://localhost:3000/login",
    ]

    # Keycloak 26.1.4 'basic' scope provides 'sub'; 'roles' provides role claim mapper.
    # Exact match prevents unintended default scopes from leaking extra claims.
    assert "basic" in web_c["defaultClientScopes"]
    assert {"basic", "profile", "email", "roles"}.issubset(
        set(web_c["defaultClientScopes"])
    )
    assert web_c["defaultClientScopes"] == ["basic", "profile", "email", "roles"]
    mappers = {m["name"]: m for m in web_c["protocolMappers"]}
    aud_cfg = mappers["agentforge-api-audience"]["config"]
    assert aud_cfg["included.client.audience"] == "agentforge-api"
    assert aud_cfg["access.token.claim"] == "true"
    assert aud_cfg["id.token.claim"] == "false"

    # Explicit least-privilege scope mappings must stay constrained to a single
    # mapping for 'agentforge-web' and defined roles, with no clientScopeMappings.
    raw_scope_mappings = realm_doc["scopeMappings"]
    assert len(raw_scope_mappings) == 1
    assert not realm_doc.get("clientScopeMappings")
    scope_mappings = {m["client"]: set(m["roles"]) for m in raw_scope_mappings}
    assert "agentforge-web" in scope_mappings
    mapped_roles = scope_mappings["agentforge-web"]
    assert mapped_roles == expected_roles
    assert mapped_roles.issubset(defined_roles)

    assert api_c["bearerOnly"] is True
    assert api_c["standardFlowEnabled"] is False
    assert api_c["implicitFlowEnabled"] is False
    assert api_c["directAccessGrantsEnabled"] is False
    assert api_c["fullScopeAllowed"] is False

    # Production config rejects dev-only insecure HTTP/cookie settings
    prod_insecure = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        API_KEY_AUTH_ENABLED=True,
        API_KEY=SecretStr("prod-api-key"),
        CORS_ORIGINS=["https://app.example.com"],
        OIDC_ENABLED=True,
        OIDC_ISSUER_URL="https://sso.example.com/realms/agentforge",
        APP_PUBLIC_BASE_URL="https://app.example.com",
        OIDC_ALLOW_INSECURE_HTTP=True,
        BFF_COOKIE_SECURE=False,
    )
    errs = prod_insecure.validate_configuration()
    assert any("OIDC_ALLOW_INSECURE_HTTP cannot be enabled" in e for e in errs)
    assert any("BFF_COOKIE_SECURE must be true" in e for e in errs)


def test_render_keycloak_realm_for_production_https() -> None:
    """Verify production Keycloak realm renderer enforces HTTPS, PKCE, and ##."""
    from scripts.render_keycloak_realm import render_keycloak_realm

    rendered = render_keycloak_realm(
        public_base_url="https://agentforge.example.com/",
        ssl_required="all",
    )
    assert rendered["sslRequired"] == "all"
    assert "users" not in rendered
    assert rendered["bruteForceProtected"] is True
    assert rendered["revokeRefreshToken"] is True
    assert rendered["refreshTokenMaxReuse"] == 0

    clients = {c["clientId"]: c for c in rendered["clients"]}
    web_c = clients["agentforge-web"]
    assert "secret" not in web_c
    assert web_c["webOrigins"] == ["https://agentforge.example.com"]
    assert web_c["redirectUris"] == [
        "https://agentforge.example.com/api/v1/auth/callback"
    ]
    assert web_c["attributes"]["pkce.code.challenge.method"] == "S256"
    assert web_c["attributes"]["post.logout.redirect.uris"] == (
        "https://agentforge.example.com/##https://agentforge.example.com/login"
    )

    with pytest.raises(ValueError, match="HTTPS is required"):
        render_keycloak_realm(
            public_base_url="http://agentforge.example.com",
            ssl_required="all",
        )

    with pytest.raises(ValueError, match="Wildcard characters"):
        render_keycloak_realm(
            public_base_url="https://*.example.com",
            ssl_required="all",
        )


def test_logout_origin_and_csrf_validation_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enforce Origin & CSRF consistently for anonymous and authenticated logout."""
    idp = MockKeycloakIdp()
    db_path = tmp_path / "logout_matrix.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)
    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience=TEST_AUDIENCE,
        allowed_algorithms=["RS256"],
        allowed_azp=[TEST_CLIENT_ID],
        http_client=idp.async_client(),
        identity_store=id_store,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", TEST_AUDIENCE)
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", TEST_CLIENT_ID)
    monkeypatch.setattr(settings, "APP_PUBLIC_BASE_URL", "https://app.agentforge.test")
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.agentforge.test"])
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", False)

    # A. Anonymous logout matrix
    anon = TestClient(app)

    # A1. No session + untrusted Origin -> 403, zero audit records added
    bad_orig = anon.post(
        "/api/v1/auth/logout",
        headers={"Origin": "https://evil.example.com"},
    )
    assert bad_orig.status_code == 403
    assert id_store.list_audit_events(event_type="logout") == []

    # A2. No session + malformed / blank / null / path Origins -> 403
    for malformed in (
        "",
        "   ",
        "null",
        "not-a-url",
        "javascript:alert(1)",
        "https://app.agentforge.test/subpath",
        "https://app.agentforge.test?q=1",
        "https://user:pass@app.agentforge.test",
    ):
        r_bad = anon.post("/api/v1/auth/logout", headers={"Origin": malformed})
        assert r_bad.status_code == 403, f"Expected 403 for Origin={malformed!r}"
    assert id_store.list_audit_events(event_type="logout") == []

    # A3. No session + trusted Origin -> 200 safe cookie clear, zero bogus logout audit
    ok_anon_orig = anon.post(
        "/api/v1/auth/logout",
        headers={"Origin": "https://app.agentforge.test"},
    )
    assert ok_anon_orig.status_code == 200
    assert ok_anon_orig.json()["logged_out"] is True
    assert id_store.list_audit_events(event_type="logout") == []

    # A4. No session + missing Origin (direct non-browser API semantics) -> 200 safe
    ok_anon_missing = anon.post("/api/v1/auth/logout")
    assert ok_anon_missing.status_code == 200
    assert ok_anon_missing.json()["logged_out"] is True
    assert id_store.list_audit_events(event_type="logout") == []

    # A5. Unknown/stale session cookie + untrusted Origin -> 403; trusted Origin -> 200
    unknown_client = TestClient(
        app, cookies={settings.BFF_COOKIE_NAME: "stale-unknown-session"}
    )
    unknown_bad = unknown_client.post(
        "/api/v1/auth/logout",
        headers={"Origin": "https://evil.example.com"},
    )
    assert unknown_bad.status_code == 403
    unknown_ok = unknown_client.post(
        "/api/v1/auth/logout",
        headers={"Origin": "https://app.agentforge.test"},
    )
    assert unknown_ok.status_code == 200
    assert id_store.list_audit_events(event_type="logout") == []

    # B & C. Authenticated logout matrix with real PKCE S256 BFF session
    authed = TestClient(app)
    login_resp = authed.get("/api/v1/auth/login", follow_redirects=False)
    assert login_resp.status_code == 302
    qs = parse_qs(urlparse(login_resp.headers["location"]).query)
    access_tok = idp.sign_jwt(
        idp.build_access_claims(sub="logout-user-1", roles=["user"])
    )
    id_tok = idp.sign_jwt(
        {
            "iss": idp.issuer,
            "sub": "logout-user-1",
            "aud": TEST_CLIENT_ID,
            "nonce": qs["nonce"][0],
            "exp": int(time.time()) + 300,
            "iat": int(time.time()),
        }
    )
    idp.next_token_response = {
        "access_token": access_tok,
        "id_token": id_tok,
        "token_type": "Bearer",
    }
    cb_resp = authed.get(
        "/api/v1/auth/callback",
        params={"code": "auth-code-logout", "state": qs["state"][0]},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    session_val = authed.cookies[settings.BFF_COOKIE_NAME]
    csrf_val = authed.cookies[settings.BFF_CSRF_COOKIE_NAME]
    assert id_store.get_bff_session(session_val) is not None

    # B1. Valid session + missing CSRF -> 403 and session remains intact
    assert (
        authed.post(
            "/api/v1/auth/logout",
            headers={"Origin": "https://app.agentforge.test"},
        ).status_code
        == 403
    )
    assert id_store.get_bff_session(session_val) is not None

    # B2. Valid session + invalid CSRF -> 403 and session remains intact
    assert (
        authed.post(
            "/api/v1/auth/logout",
            headers={
                "Origin": "https://app.agentforge.test",
                "X-CSRF-Token": "wrong-csrf-token",
            },
        ).status_code
        == 403
    )
    assert id_store.get_bff_session(session_val) is not None

    # B3. Valid session + valid CSRF + untrusted Origin -> 403, session intact
    assert (
        authed.post(
            "/api/v1/auth/logout",
            headers={
                "Origin": "https://evil.example.com",
                "X-CSRF-Token": csrf_val,
            },
        ).status_code
        == 403
    )
    assert id_store.get_bff_session(session_val) is not None

    # B4. Valid session + trusted Origin + valid CSRF -> 200, invalidated & audited
    ok_logout = authed.post(
        "/api/v1/auth/logout",
        headers={
            "Origin": "https://app.agentforge.test",
            "X-CSRF-Token": csrf_val,
        },
    )
    assert ok_logout.status_code == 200
    assert ok_logout.json()["logged_out"] is True
    assert session_val not in ok_logout.text
    assert csrf_val not in ok_logout.text
    assert id_store.get_bff_session(session_val) is None
    assert authed.get("/api/v1/auth/me").status_code == 401

    logout_audits = id_store.list_audit_events(event_type="logout")
    assert len(logout_audits) == 1
    assert logout_audits[0].actor_id.startswith("usr_")
    assert logout_audits[0].subject == "logout-user-1"

    # C. Repeated logout after invalidation returns 200 safely & adds no duplicate audit
    repeat_resp = authed.post(
        "/api/v1/auth/logout",
        headers={"Origin": "https://app.agentforge.test"},
    )
    assert repeat_resp.status_code == 200
    assert len(id_store.list_audit_events(event_type="logout")) == 1
