"""Isolated local FastAPI + Ephemeral OIDC test server for Playwright real-backend E2E.

NEVER imports or modifies production databases or real GitHub/Keycloak instances.
Creates an ephemeral temporary SQLite database and RSA signing keypair per run.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Configure isolated test environment BEFORE importing AgentForge backend modules
_TMP_DIR_OBJ = tempfile.TemporaryDirectory(prefix="agentforge_playwright_e2e_")
TMP_DIR = Path(_TMP_DIR_OBJ.name)
DB_PATH = TMP_DIR / "e2e_governance.db"

os.environ["ENVIRONMENT"] = "development"
os.environ["AI_PROVIDER"] = "mock"
os.environ["GENERATION_PROVIDER"] = "mock"
os.environ["API_KEY_AUTH_ENABLED"] = "true"
os.environ["API_KEY"] = "e2e-internal-gateway-api-key"
os.environ["EXECUTION_BROKER_AUTH_TOKEN"] = "e2e-internal-broker-token"  # noqa: S105
os.environ["OIDC_ENABLED"] = "true"
os.environ["OIDC_ISSUER_URL"] = "http://127.0.0.1:18012/realms/agentforge"
os.environ["OIDC_DISCOVERY_URL"] = (
    "http://127.0.0.1:18012/realms/agentforge/.well-known/openid-configuration"
)
os.environ["OIDC_JWKS_URI"] = (
    "http://127.0.0.1:18012/realms/agentforge/protocol/openid-connect/certs"
)
os.environ["OIDC_AUDIENCE"] = "agentforge-api"
os.environ["OIDC_WEB_CLIENT_ID"] = "agentforge-web"
os.environ["OIDC_WEB_CLIENT_SECRET"] = "e2e-web-client-secret"  # noqa: S105
os.environ["OIDC_ALLOW_INSECURE_HTTP"] = "true"
os.environ["BFF_COOKIE_SECURE"] = "false"
os.environ["APP_PUBLIC_BASE_URL"] = "http://127.0.0.1:4173"
os.environ["CORS_ORIGINS"] = '["http://127.0.0.1:4173","http://localhost:4173"]'
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"

import jwt  # noqa: E402
import uvicorn  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from backend.app.api.routes import approval as approval_routes  # noqa: E402
from backend.app.approval.artifact_vault import (  # noqa: E402
    ArtifactEvidence,
    ArtifactProvenance,
    ArtifactType,
    SqliteArtifactVault,
)
from backend.app.approval.governance_store import SqliteGovernanceStore  # noqa: E402
from backend.app.approval.identity import (  # noqa: E402
    ProductionIdentityProvider,
    UserIdentity,
)
from backend.app.approval.identity_store import SqliteIdentityStore  # noqa: E402
from backend.app.approval.models import (  # noqa: E402
    ApprovalRiskLevel,
    ApprovalRole,
    ArtifactBinding,
)
from backend.app.approval.release_provider import MockReleaseProvider  # noqa: E402
from backend.app.approval.service import ApprovalService  # noqa: E402
from backend.app.execution.models import (  # noqa: E402
    ExecutionResult,
    ExecutionStatus,
    VerificationReport,
)
from backend.app.main import app  # noqa: E402
from backend.app.orchestration.context import WorkflowContext  # noqa: E402
from backend.app.orchestration.models import WorkflowRun  # noqa: E402
from backend.app.orchestration.service import (  # noqa: E402
    OrchestrationService,
    get_orchestration_service,
)
from backend.app.orchestration.stage_registry import (  # noqa: E402
    create_default_stage_registry,
)
from backend.app.orchestration.states import StageType, WorkflowStatus  # noqa: E402
from backend.app.orchestration.storage import InMemoryWorkflowStore  # noqa: E402
from backend.app.planning.models import (  # noqa: E402
    ChangeType,
    FileChange,
    ImplementationPlan,
    PlanTask,
    TestPlan,
)
from backend.app.review.models import (  # noqa: E402
    ReviewReport,
    ReviewStatus,
    ReviewSummary,
)


def _b64url_int(val: int) -> str:
    raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class EphemeralOidcState:
    """In-memory ephemeral RSA IdP supporting PKCE S256 and selectable personas."""

    def __init__(self, issuer: str) -> None:
        self.issuer = issuer
        self.kid = "e2e-rsa-kid-1"
        self.private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        pub_numbers = self.private_key.public_key().public_numbers()
        self.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": self.kid,
                    "use": "sig",
                    "alg": "RS256",
                    "n": _b64url_int(pub_numbers.n),
                    "e": _b64url_int(pub_numbers.e),
                }
            ]
        }
        self.active_persona = "alice"
        self.personas: dict[str, dict[str, Any]] = {
            "alice": {
                "sub": "sub-alice",
                "preferred_username": "alice.writer",
                "name": "Alice Writer",
                "email": "alice@e2e.local",
                "roles": ["user", "requester"],
            },
            "bob": {
                "sub": "sub-bob",
                "preferred_username": "bob.approver",
                "name": "Bob Approver",
                "email": "bob@e2e.local",
                "roles": ["approver", "operator"],
            },
            "carol": {
                "sub": "sub-carol",
                "preferred_username": "carol.kcadmin",
                "name": "Carol Keycloak Admin",
                "email": "carol@e2e.local",
                "roles": ["administrator"],
            },
        }
        self.codes: dict[str, dict[str, str]] = {}

    def sign_jwt(self, claims: dict[str, Any]) -> str:
        return jwt.encode(
            claims,
            self.private_key,
            algorithm="RS256",
            headers={"kid": self.kid, "typ": "JWT"},
        )

    def build_tokens(self, persona_key: str, nonce: str) -> dict[str, Any]:
        p = self.personas[persona_key]
        now = int(time.time())
        access_claims = {
            "iss": self.issuer,
            "sub": p["sub"],
            "aud": "agentforge-api",
            "typ": "Bearer",
            "azp": "agentforge-web",
            "preferred_username": p["preferred_username"],
            "name": p["name"],
            "email": p["email"],
            "email_verified": True,
            "realm_access": {"roles": p["roles"]},
            "iat": now,
            "nbf": now,
            "exp": now + 300,
            "jti": secrets.token_hex(12),
        }
        id_claims = {
            "iss": self.issuer,
            "sub": p["sub"],
            "aud": "agentforge-web",
            "nonce": nonce,
            "preferred_username": p["preferred_username"],
            "name": p["name"],
            "email": p["email"],
            "email_verified": True,
            "iat": now,
            "nbf": now,
            "exp": now + 300,
        }
        return {
            "access_token": self.sign_jwt(access_claims),
            "id_token": self.sign_jwt(id_claims),
            "token_type": "Bearer",
            "expires_in": 300,
        }


def _make_oidc_handler(idp: EphemeralOidcState) -> type[BaseHTTPRequestHandler]:
    class OidcHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status_code: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/realms/agentforge/.well-known/openid-configuration":
                auth_ep = f"{idp.issuer}/protocol/openid-connect/auth"
                tok_ep = f"{idp.issuer}/protocol/openid-connect/token"
                jwks_ep = f"{idp.issuer}/protocol/openid-connect/certs"
                end_ep = f"{idp.issuer}/protocol/openid-connect/logout"
                self._send_json(
                    200,
                    {
                        "issuer": idp.issuer,
                        "authorization_endpoint": auth_ep,
                        "token_endpoint": tok_ep,
                        "jwks_uri": jwks_ep,
                        "end_session_endpoint": end_ep,
                    },
                )
                return

            if parsed.path == "/realms/agentforge/protocol/openid-connect/certs":
                self._send_json(200, idp.jwks)
                return

            if parsed.path == "/realms/agentforge/protocol/openid-connect/auth":
                qs = parse_qs(parsed.query)
                redirect_uri = qs.get("redirect_uri", [""])[0]
                state = qs.get("state", [""])[0]
                nonce = qs.get("nonce", [""])[0]
                challenge = qs.get("code_challenge", [""])[0]
                method = qs.get("code_challenge_method", [""])[0]
                if method != "S256" or not challenge:
                    self._send_json(
                        400,
                        {"error": "invalid_request", "detail": "PKCE S256 required"},
                    )
                    return
                code = secrets.token_urlsafe(16)
                idp.codes[code] = {
                    "nonce": nonce,
                    "challenge": challenge,
                    "redirect_uri": redirect_uri,
                    "persona": idp.active_persona,
                }
                sep = "&" if "?" in redirect_uri else "?"
                loc = f"{redirect_uri}{sep}{urlencode({'code': code, 'state': state})}"
                self.send_response(302)
                self.send_header("Location", loc)
                self.end_headers()
                return

            if parsed.path == "/realms/agentforge/protocol/openid-connect/logout":
                qs = parse_qs(parsed.query)
                default_logout = "http://127.0.0.1:4173/login"
                post_logout = qs.get("post_logout_redirect_uri", [default_logout])[0]
                self.send_response(302)
                self.send_header("Location", post_logout)
                self.end_headers()
                return

            if parsed.path == "/health":
                self._send_json(200, {"status": "ok"})
                return

            self._send_json(404, {"detail": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else ""

            if parsed.path == "/_e2e/persona":
                qs = parse_qs(parsed.query)
                persona = qs.get("name", ["alice"])[0]
                if persona not in idp.personas:
                    self._send_json(400, {"detail": f"Unknown persona: {persona}"})
                    return
                idp.active_persona = persona
                self._send_json(200, {"active_persona": idp.active_persona})
                return

            if parsed.path == "/realms/agentforge/protocol/openid-connect/token":
                form = parse_qs(raw_body)
                code = form.get("code", [""])[0]
                verifier = form.get("code_verifier", [""])[0]
                redirect_uri = form.get("redirect_uri", [""])[0]
                entry = idp.codes.pop(code, None)
                if entry is None:
                    self._send_json(400, {"error": "invalid_grant"})
                    return
                digest = hashlib.sha256(verifier.encode("ascii")).digest()
                computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
                if computed != entry["challenge"] or (
                    redirect_uri != entry["redirect_uri"]
                ):
                    self._send_json(400, {"error": "invalid_grant"})
                    return
                tokens = idp.build_tokens(entry["persona"], entry["nonce"])
                self._send_json(200, tokens)
                return

            self._send_json(404, {"detail": "Not found"})

    return OidcHandler


def _seed_backend(idp: EphemeralOidcState) -> None:
    vault = SqliteArtifactVault(db_path=DB_PATH)
    gov_store = SqliteGovernanceStore(db_path=DB_PATH, vault=vault)
    id_store = SqliteIdentityStore(db_path=DB_PATH, vault=vault)

    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience="agentforge-api",
        identity_store=id_store,
        require_https=False,
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )
    approval_routes.approval_service = svc

    wf_store = InMemoryWorkflowStore()
    wf_svc = OrchestrationService(
        store=wf_store,
        stage_registry=create_default_stage_registry(),
    )
    app.dependency_overrides[get_orchestration_service] = lambda: wf_svc

    bootstrap_admin_rec = id_store.ensure_user(
        actor_id="bootstrap_admin",
        username="bootstrap_admin",
        display_name="Bootstrap Admin",
        email="bootstrap@e2e.local",
        email_verified=True,
        roles=[ApprovalRole.ADMIN],
        repository_permissions={},
    )
    bootstrap_admin = UserIdentity(
        actor_id=bootstrap_admin_rec.actor_id,
        username=bootstrap_admin_rec.username,
        display_name=bootstrap_admin_rec.display_name,
        roles=[ApprovalRole.ADMIN],
        auth_provider="local",
    )

    alice = id_store.resolve_or_provision_oidc_identity(
        issuer=idp.issuer,
        subject="sub-alice",
        username="alice.writer",
        display_name="Alice Writer",
        email="alice@e2e.local",
        email_verified=True,
        auto_provision=True,
    )
    for perm in ("read", "write"):
        id_store.grant_repository_permission(
            authorizing_actor=bootstrap_admin,
            target_actor_id=alice.actor_id,
            repository_id="acme/e2e-repo",
            permission=perm,
        )

    bob = id_store.resolve_or_provision_oidc_identity(
        issuer=idp.issuer,
        subject="sub-bob",
        username="bob.approver",
        display_name="Bob Approver",
        email="bob@e2e.local",
        email_verified=True,
        auto_provision=True,
    )
    for perm in ("read", "approve", "release"):
        id_store.grant_repository_permission(
            authorizing_actor=bootstrap_admin,
            target_actor_id=bob.actor_id,
            repository_id="acme/e2e-repo",
            permission=perm,
        )

    # Carol is a Keycloak ADMIN with zero explicit repository permissions.
    id_store.resolve_or_provision_oidc_identity(
        issuer=idp.issuer,
        subject="sub-carol",
        username="carol.kcadmin",
        display_name="Carol Keycloak Admin",
        email="carol@e2e.local",
        email_verified=True,
        auto_provision=True,
    )

    # Isolated user on acme/secret-repo to verify cross-repo denials.
    dana = id_store.resolve_or_provision_oidc_identity(
        issuer=idp.issuer,
        subject="sub-dana",
        username="dana.secret",
        display_name="Dana Secret",
        email="dana@e2e.local",
        email_verified=True,
        auto_provision=True,
    )
    for perm in ("read", "write"):
        id_store.grant_repository_permission(
            authorizing_actor=bootstrap_admin,
            target_actor_id=dana.actor_id,
            repository_id="acme/secret-repo",
            permission=perm,
        )

    patch = (
        "diff --git a/app/main.py b/app/main.py\n"
        "--- a/app/main.py\n"
        "+++ b/app/main.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def greet():\n"
        "+    # <img src=x onerror=alert(1)> safely rendered\n"
        '     return "hello"\n'
    )
    patch_hash = hashlib.sha256(patch.encode("utf-8")).hexdigest()
    plan_obj = ImplementationPlan(
        id="plan-e2e-1",
        objective="Update greet message safely",
        summary="Safe comment update",
        files_to_modify=[
            FileChange(
                path="app/main.py",
                change_type=ChangeType.MODIFY,
                reason="Update",
            )
        ],
        files_to_create=[],
        tasks=[
            PlanTask(
                task_id="T-1",
                title="Update main.py",
                description="Add comment",
                order=1,
                target_files=["app/main.py"],
                change_type=ChangeType.MODIFY,
                verification="pytest",
                addressed_requirements=["REQ-1"],
            )
        ],
        test_plan=TestPlan(existing_tests=["tests/test_main.py"]),
    )
    plan_hash = hashlib.sha256(plan_obj.model_dump_json().encode("utf-8")).hexdigest()
    verif_report = VerificationReport(
        execution_id="exec-e2e-1",
        execution_success=True,
        patch_applied=True,
        tests_executed=True,
        verification_passed=True,
        execution_result=ExecutionResult(
            execution_id="exec-e2e-1",
            status=ExecutionStatus.COMPLETED,
            exit_code=0,
            duration_seconds=1.2,
        ),
    )
    verif_hash = hashlib.sha256(
        verif_report.model_dump_json().encode("utf-8")
    ).hexdigest()
    review_report = ReviewReport(
        review_id="rev-e2e-1",
        repository_path="acme/e2e-repo",
        status=ReviewStatus.APPROVED,
        summary=ReviewSummary(
            review_status=ReviewStatus.APPROVED,
            approval_recommended=True,
            quality_score=95.0,
        ),
    )
    review_hash = hashlib.sha256(
        review_report.model_dump_json().encode("utf-8")
    ).hexdigest()

    sample_changes = [
        {"path": "app/main.py", "change_type": "modify", "content": "+comment"}
    ]
    stored = vault.store_patch_artifact(
        repository_id="acme/e2e-repo",
        candidate_id="rc-e2e-vault-001",
        artifact_type=ArtifactType.GENERATED_PATCH,
        patch_content=patch,
        evidence=ArtifactEvidence(
            plan=plan_obj.model_dump(mode="json"),
            generation_result={"generation_id": "gen-e2e-1", "changes": sample_changes},
            verification_report=verif_report.model_dump(mode="json"),
            review_report=review_report.model_dump(mode="json"),
            authorized_files=["app/main.py"],
            plan_id="plan-e2e-1",
            plan_hash=plan_hash,
            generation_id="gen-e2e-1",
            verification_id="exec-e2e-1",
            verification_hash=verif_hash,
            review_id="rev-e2e-1",
            review_hash=review_hash,
        ),
        provenance=ArtifactProvenance(
            source_stage="code_generation",
            created_by=alice.actor_id,
            provider_type="mock",
        ),
        owner_id=alice.actor_id,
    )

    alice_identity = UserIdentity(
        actor_id=alice.actor_id,
        username=alice.username,
        display_name=alice.display_name,
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"acme/e2e-repo": ["read", "write"]},
        auth_provider="keycloak",
    )
    req = svc.create_approval_request(
        actor=alice_identity,
        repository_id="acme/e2e-repo",
        release_candidate_id="rc-e2e-vault-001",
        risk_level=ApprovalRiskLevel.MEDIUM,
        artifact_binding=ArtifactBinding(
            patch_hash=patch_hash,
            plan_id="plan-e2e-1",
            plan_hash=plan_hash,
            verification_id="exec-e2e-1",
            verification_hash=verif_hash,
            review_id="rev-e2e-1",
            review_hash=review_hash,
            target_branch="main",
            artifact_id=stored.artifact_id,
            artifact_version=stored.artifact_version,
            evidence_digest=stored.evidence_digest,
        ),
        plan_id="plan-e2e-1",
        generation_id="gen-e2e-1",
        execution_id="exec-e2e-1",
        review_id="rev-e2e-1",
    )

    active_run = WorkflowRun(
        workflow_id="wf-e2e-active",
        status=WorkflowStatus.RUNNING,
        current_stage=StageType.HUMAN_APPROVAL,
        requested_by=alice.actor_id,
        repository_reference="acme/e2e-repo",
        issue_reference="ISSUE-ACTIVE-E2E",
        target_branch="main",
    )
    active_ctx = WorkflowContext(
        workflow_id="wf-e2e-active",
        repository_id="acme/e2e-repo",
        issue_reference="ISSUE-ACTIVE-E2E",
        target_branch="main",
        current_stage=StageType.HUMAN_APPROVAL,
    )
    active_ctx.artifacts.approval_id = req.approval_id
    asyncio.run(wf_store.save(active_run, active_ctx))

    secret_stored = vault.store_patch_artifact(
        repository_id="acme/secret-repo",
        candidate_id="rc-secret-001",
        artifact_type=ArtifactType.GENERATED_PATCH,
        patch_content=patch,
        evidence=ArtifactEvidence(
            plan=plan_obj.model_dump(mode="json"),
            generation_result={
                "generation_id": "gen-secret-1",
                "changes": sample_changes,
            },
            authorized_files=["app/main.py"],
            plan_id="plan-e2e-1",
            plan_hash=plan_hash,
            generation_id="gen-secret-1",
        ),
        provenance=ArtifactProvenance(
            source_stage="code_generation",
            created_by=dana.actor_id,
            provider_type="mock",
        ),
        owner_id=dana.actor_id,
    )
    dana_identity = UserIdentity(
        actor_id=dana.actor_id,
        username=dana.username,
        display_name=dana.display_name,
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={"acme/secret-repo": ["read", "write"]},
        auth_provider="keycloak",
    )
    secret_req = svc.create_approval_request(
        actor=dana_identity,
        repository_id="acme/secret-repo",
        release_candidate_id="rc-secret-001",
        risk_level=ApprovalRiskLevel.MEDIUM,
        artifact_binding=ArtifactBinding(
            patch_hash=patch_hash,
            plan_id="plan-e2e-1",
            plan_hash=plan_hash,
            target_branch="main",
            artifact_id=secret_stored.artifact_id,
            artifact_version=secret_stored.artifact_version,
            evidence_digest=secret_stored.evidence_digest,
        ),
    )

    print(
        json.dumps(
            {
                "e2e_approval_id": req.approval_id,
                "secret_approval_id": secret_req.approval_id,
                "patch_hash": patch_hash,
            }
        ),
        flush=True,
    )


def main() -> None:
    idp = EphemeralOidcState(issuer=os.environ["OIDC_ISSUER_URL"])
    oidc_server = ThreadingHTTPServer(("127.0.0.1", 18012), _make_oidc_handler(idp))
    oidc_thread = threading.Thread(target=oidc_server.serve_forever, daemon=True)
    oidc_thread.start()

    _seed_backend(idp)
    try:
        uvicorn.run(app, host="127.0.0.1", port=18011, log_level="warning")
    finally:
        oidc_server.shutdown()
        _TMP_DIR_OBJ.cleanup()


if __name__ == "__main__":
    main()
