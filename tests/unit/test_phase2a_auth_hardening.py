"""Phase 2A security regression tests for repo ACLs, BFF ergonomics, & concurrency."""

from __future__ import annotations

import hashlib
import secrets
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.app.api.routes import (
    approval as approval_routes,
)
from backend.app.api.routes import (
    debugging as debugging_routes,
)
from backend.app.api.routes import (
    execution as execution_routes,
)
from backend.app.api.routes import (
    generation as generation_routes,
)
from backend.app.api.routes import (
    review as review_routes,
)
from backend.app.approval.artifact_vault import (
    ArtifactEvidence,
    ArtifactProvenance,
    ArtifactType,
    SqliteArtifactVault,
)
from backend.app.approval.authorization import AuthorizationEngine
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import (
    ProductionIdentityProvider,
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.identity_store import SqliteIdentityStore
from backend.app.approval.models import ApprovalRole
from backend.app.approval.release_provider import MockReleaseProvider
from backend.app.approval.service import ApprovalService
from backend.app.core.config import settings
from backend.app.debugging.models import (
    RepairAttempt,
    RepairEvaluationVerdict,
    RepairResult,
    RepairState,
)
from backend.app.execution.docker_runner import DockerRunner, MockDockerClient
from backend.app.execution.service import ExecutionService
from backend.app.generation.service import GenerationService
from backend.app.main import app
from backend.app.orchestration.service import (
    OrchestrationService,
    get_orchestration_service,
)
from backend.app.orchestration.stage_registry import create_default_stage_registry
from backend.app.orchestration.states import StageType
from backend.app.orchestration.storage import InMemoryWorkflowStore
from backend.app.planning.models import (
    ChangeType,
    FileChange,
    ImplementationPlan,
    PlanTask,
    TestPlan,
)
from backend.app.review.service import ReviewService
from tests.unit.test_keycloak_oidc_integration import MockKeycloakIdp


def _setup_oidc_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    MockKeycloakIdp,
    SqliteArtifactVault,
    SqliteGovernanceStore,
    SqliteIdentityStore,
    ApprovalService,
]:
    idp = MockKeycloakIdp()
    db_path = tmp_path / "phase2a.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_store = SqliteIdentityStore(db_path=db_path, vault=vault)

    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER_URL", idp.issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", "agentforge-api")
    monkeypatch.setattr(settings, "OIDC_WEB_CLIENT_ID", "agentforge-web")
    monkeypatch.setattr(
        settings, "OIDC_WEB_CLIENT_SECRET", SecretStr("secret-web-client")
    )
    monkeypatch.setattr(settings, "OIDC_ALLOW_INSECURE_HTTP", True)
    monkeypatch.setattr(settings, "BFF_COOKIE_SECURE", False)
    monkeypatch.setattr(settings, "APP_PUBLIC_BASE_URL", "http://testserver")

    provider = ProductionIdentityProvider(
        issuer_url=idp.issuer,
        audience="agentforge-api",
        identity_store=id_store,
        require_https=False,
        http_client=idp.async_client(),
    )
    svc = ApprovalService(
        identity_provider=provider,
        artifact_vault=vault,
        governance_store=gov_store,
        identity_store=id_store,
        release_provider=MockReleaseProvider(),
    )
    monkeypatch.setattr(approval_routes, "approval_service", svc)
    return idp, vault, gov_store, id_store, svc


def _provision_actor_with_jwt(
    idp: MockKeycloakIdp,
    id_store: SqliteIdentityStore,
    admin_actor: UserIdentity,
    *,
    sub: str,
    kc_roles: list[str],
    repo_perms: dict[str, list[str]],
) -> tuple[str, str]:
    tok = idp.sign_jwt(idp.build_access_claims(sub=sub, roles=kc_roles))
    stored = id_store.resolve_or_provision_oidc_identity(
        issuer=idp.issuer,
        subject=sub,
        username=sub,
        display_name=sub,
        email=f"{sub}@example.com",
        email_verified=True,
        auto_provision=True,
    )
    for repo_id, perms in repo_perms.items():
        for perm in perms:
            id_store.grant_repository_permission(
                authorizing_actor=admin_actor,
                target_actor_id=stored.actor_id,
                repository_id=repo_id,
                permission=perm,
            )
    return stored.actor_id, tok


def _bootstrap_admin(id_store: SqliteIdentityStore) -> UserIdentity:
    admin_rec = id_store.ensure_user(
        actor_id="bootstrap_admin",
        username="bootstrap_admin",
        display_name="Bootstrap Admin",
        email="admin@example.com",
        email_verified=True,
        roles=[ApprovalRole.ADMIN],
        repository_permissions={},
    )
    return UserIdentity(
        actor_id=admin_rec.actor_id,
        username=admin_rec.username,
        display_name=admin_rec.display_name,
        roles=[ApprovalRole.ADMIN],
        auth_provider="keycloak",
    )


def _create_bff_session_client(
    idp: MockKeycloakIdp,
    id_store: SqliteIdentityStore,
    *,
    sub: str,
    kc_roles: list[str],
) -> tuple[TestClient, str]:
    _ = id_store
    client = TestClient(app)
    login_resp = client.get(
        "/api/v1/auth/login",
        params={"next": "/approvals"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    qs = parse_qs(urlparse(login_resp.headers["location"]).query)
    state_val = qs["state"][0]
    nonce_val = qs["nonce"][0]
    access_tok = idp.sign_jwt(idp.build_access_claims(sub=sub, roles=kc_roles))
    id_tok = idp.sign_jwt(
        {
            "iss": idp.issuer,
            "sub": sub,
            "aud": "agentforge-web",
            "nonce": nonce_val,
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
        params={"code": f"code-{sub}", "state": state_val},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    csrf_tok = cb_resp.cookies[settings.BFF_CSRF_COOKIE_NAME]
    return client, csrf_tok


def _build_isolated_workflow_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    vault: SqliteArtifactVault,
    svc: ApprovalService,
    exec_svc: ExecutionService,
    rev_svc: ReviewService,
    repo_map: dict[str, Path],
) -> OrchestrationService:
    """Create isolated OrchestrationService scoped to tmp fixture repos."""
    registry = create_default_stage_registry(artifact_vault=vault, approval_service=svc)
    exec_adapter = registry.get_adapter(StageType.EXECUTION_VERIFICATION)
    exec_adapter.service = exec_svc  # type: ignore[attr-defined]
    rev_adapter = registry.get_adapter(StageType.CODE_REVIEW)
    rev_adapter.service = rev_svc  # type: ignore[attr-defined]
    wf_svc = OrchestrationService(
        store=InMemoryWorkflowStore(),
        stage_registry=registry,
    )
    orig_execute = wf_svc.executor.execute

    async def _scoped_execute(run: Any, context: Any) -> Any:
        if context.repository_path is None and run.repository_reference in repo_map:
            context.repository_path = repo_map[run.repository_reference]
        return await orig_execute(run, context)

    monkeypatch.setattr(wf_svc.executor, "execute", _scoped_execute)
    return wf_svc


def test_cross_repo_authorization_across_all_routers_and_no_kc_admin_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enforce READ/WRITE/TRIAGE/EXECUTION ACLs across every repo-scoped router."""
    fixture_src = Path("agentforge-fixtures/sample-project").resolve()
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    shutil.copytree(fixture_src, repo_a)
    shutil.copytree(fixture_src, repo_b)

    idp, _vault, _gov, id_store, _svc = _setup_oidc_sandbox(tmp_path, monkeypatch)
    bootstrap_admin = _bootstrap_admin(id_store)

    # Fresh service instances for isolation
    gen_svc = GenerationService()
    exec_svc = ExecutionService(
        docker_runner=DockerRunner(
            docker_client=MockDockerClient(available=True, simulated_exit_code=0)
        ),
        generation_service=gen_svc,
    )
    rev_svc = ReviewService(generation_service=gen_svc, execution_service=exec_svc)
    wf_svc = _build_isolated_workflow_service(
        monkeypatch,
        vault=_vault,
        svc=_svc,
        exec_svc=exec_svc,
        rev_svc=rev_svc,
        repo_map={"org/repo-a": repo_a, "org/repo-b": repo_b},
    )
    monkeypatch.setattr(generation_routes, "generation_service", gen_svc)
    monkeypatch.setattr(execution_routes, "execution_service", exec_svc)
    monkeypatch.setattr(
        debugging_routes.debugging_service, "execution_service", exec_svc
    )
    monkeypatch.setattr(review_routes, "review_service", rev_svc)
    app.dependency_overrides[get_orchestration_service] = lambda: wf_svc

    try:
        # Provision distinct least-privilege users + Keycloak ADMIN with zero repo ACLs
        _, writer_a_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="kc-writer-a",
            kc_roles=["requester"],
            repo_perms={str(repo_a.resolve()): ["write"], "org/repo-a": ["write"]},
        )
        _, reader_a_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="kc-reader-a",
            kc_roles=["user"],
            repo_perms={str(repo_a.resolve()): ["read"], "org/repo-a": ["read"]},
        )
        _, reviewer_a_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="kc-reviewer-a",
            kc_roles=["reviewer"],
            repo_perms={str(repo_a.resolve()): ["triage"]},
        )
        _, approver_a_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="kc-approver-a",
            kc_roles=["approver"],
            repo_perms={str(repo_a.resolve()): ["approve"]},
        )
        _, release_a_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="kc-release-a",
            kc_roles=["operator"],
            repo_perms={str(repo_a.resolve()): ["release"]},
        )
        _, kc_admin_no_acl_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="kc-admin-empty",
            kc_roles=["administrator"],
            repo_perms={},
        )

        # Shared API key enabled too -> MUST NOT bypass tenant ACLs in OIDC mode
        monkeypatch.setattr(settings, "API_KEY_AUTH_ENABLED", True)
        monkeypatch.setattr(settings, "API_KEY", SecretStr("shared-svc-key-123"))

        client = TestClient(app)

        # 0. Shared X-API-Key alone cannot bypass OIDC/repo ACLs
        assert (
            client.get(
                "/api/v1/repositories", headers={"x-api-key": "shared-svc-key-123"}
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/repositories/analyze",
                json={"path": str(repo_a)},
                headers={"x-api-key": "shared-svc-key-123"},
            ).status_code
            == 401
        )

        # 1. Keycloak ADMIN with zero repo ACLs is denied 403 across EVERY router
        admin_hdr = {"Authorization": f"Bearer {kc_admin_no_acl_tok}"}
        for method, path, body in (
            ("POST", "/api/v1/repositories/analyze", {"path": str(repo_a)}),
            (
                "POST",
                "/api/v1/repositories/search",
                {"repository_path": str(repo_a), "query": "main"},
            ),
            (
                "POST",
                "/api/v1/issues/context",
                {
                    "repository_path": str(repo_a),
                    "title": "Fix bug",
                    "description": "x",
                },
            ),
            (
                "POST",
                "/api/v1/planning/create",
                {
                    "repository_path": str(repo_a),
                    "title": "Fix bug",
                    "description": "x",
                },
            ),
            (
                "POST",
                "/api/v1/generation/create",
                {
                    "repository_path": str(repo_a),
                    "title": "Fix bug",
                    "description": "x",
                },
            ),
            ("POST", "/api/v1/execution/create", {"repository_path": str(repo_a)}),
            (
                "POST",
                "/api/v1/debugging/repair",
                {"repository_path": str(repo_a), "execution_id": "exec-x"},
            ),
            (
                "POST",
                "/api/v1/reviews/create",
                {"review_id": "REV-ADMIN-DENY", "repository_path": str(repo_a)},
            ),
            (
                "POST",
                "/api/v1/workflows",
                {
                    "repository_id": "org/repo-a",
                    "issue_reference": "ISS-1",
                    "requested_by": "spoof",
                },
            ),
        ):
            r = client.request(method, path, json=body, headers=admin_hdr)
            assert r.status_code == 403, (
                f"Expected 403 for {method} {path}, got {r.status_code}"
            )

        # 2. Path traversal onto repo_b from repo_a denied even for writer_a
        writer_hdr = {"Authorization": f"Bearer {writer_a_tok}"}
        traversal_path = str(repo_a / ".." / "repo_b")
        assert (
            client.post(
                "/api/v1/repositories/analyze",
                json={"path": traversal_path},
                headers=writer_hdr,
            ).status_code
            == 403
        )
        # Unauthorized repo existence probe returns 403 (not 404) before disk touch
        missing_unauth = str(tmp_path / "does_not_exist_secret_repo")
        assert (
            client.post(
                "/api/v1/repositories/analyze",
                json={"path": missing_unauth},
                headers=writer_hdr,
            ).status_code
            == 403
        )

        # 3. READ-only actor can inspect/search, DENIED on WRITE / EXECUTE / REVIEW
        reader_hdr = {"Authorization": f"Bearer {reader_a_tok}"}
        assert (
            client.post(
                "/api/v1/repositories/search",
                json={"repository_path": str(repo_a), "query": "main"},
                headers=reader_hdr,
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/issues/context",
                json={
                    "repository_path": str(repo_a),
                    "title": "Inspect main",
                    "description": "main",
                },
                headers=reader_hdr,
            ).status_code
            == 200
        )
        for denied_path, denied_body in (
            ("/api/v1/repositories/analyze", {"path": str(repo_a)}),
            (
                "/api/v1/planning/create",
                {
                    "repository_path": str(repo_a),
                    "title": "Fix main",
                    "description": "x",
                },
            ),
            (
                "/api/v1/generation/create",
                {
                    "repository_path": str(repo_a),
                    "title": "Fix main",
                    "description": "x",
                },
            ),
            ("/api/v1/execution/create", {"repository_path": str(repo_a)}),
            (
                "/api/v1/debugging/repair",
                {"repository_path": str(repo_a), "execution_id": "exec-x"},
            ),
            (
                "/api/v1/reviews/create",
                {"review_id": "REV-READER", "repository_path": str(repo_a)},
            ),
            (
                "/api/v1/workflows",
                {
                    "repository_id": "org/repo-a",
                    "issue_reference": "ISS-1",
                    "requested_by": "kc-reader-a",
                },
            ),
        ):
            assert (
                client.post(
                    denied_path, json=denied_body, headers=reader_hdr
                ).status_code
                == 403
            )

        # 4. Execution & Repair strictly require WRITE (APPROVE/RELEASE/TRIAGE denied)
        for distinct_tok in (reviewer_a_tok, approver_a_tok, release_a_tok):
            hdr = {"Authorization": f"Bearer {distinct_tok}"}
            assert (
                client.post(
                    "/api/v1/execution/create",
                    json={"repository_path": str(repo_a)},
                    headers=hdr,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/debugging/repair",
                    json={"repository_path": str(repo_a), "execution_id": "exec-x"},
                    headers=hdr,
                ).status_code
                == 403
            )

        # 5. Distinct REVIEW (TRIAGE) permission: reviewer reviews, not write/approve
        rev_hdr = {"Authorization": f"Bearer {reviewer_a_tok}"}
        assert (
            client.post(
                "/api/v1/reviews/create",
                json={"review_id": "REV-A-1", "repository_path": str(repo_a)},
                headers=rev_hdr,
            ).status_code
            == 200
        )
        # Approve-only and Release-only cannot run reviews or write
        assert (
            client.post(
                "/api/v1/reviews/create",
                json={"review_id": "REV-APP", "repository_path": str(repo_a)},
                headers={"Authorization": f"Bearer {approver_a_tok}"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/reviews/create",
                json={"review_id": "REV-REL", "repository_path": str(repo_a)},
                headers={"Authorization": f"Bearer {release_a_tok}"},
            ).status_code
            == 403
        )

        # 6. Create generation, execution, repair, review, and workflow on repo_a
        assert (
            client.post(
                "/api/v1/repositories/analyze",
                json={"path": str(repo_a)},
                headers=writer_hdr,
            ).status_code
            == 200
        )
        plan_resp = client.post(
            "/api/v1/planning/create",
            json={
                "repository_path": str(repo_a),
                "title": "Fix bug",
                "description": "Update main",
            },
            headers=writer_hdr,
        )
        assert plan_resp.status_code == 200

        gen_resp = client.post(
            "/api/v1/generation/create",
            json={
                "repository_path": str(repo_a),
                "title": "Fix verify_token in app/auth.py",
                "description": "Update auth",
            },
            headers=writer_hdr,
        )
        assert gen_resp.status_code == 200
        gen_id = gen_resp.json()["generation_id"]

        exec_resp = client.post(
            "/api/v1/execution/create",
            json={"repository_path": str(repo_a), "generation_id": gen_id},
            headers=writer_hdr,
        )
        assert exec_resp.status_code == 200
        exec_id = exec_resp.json()["execution_id"]

        # Seed a repair session directly for repo_a read isolation check
        repair_id = "rep-a-001"
        debugging_routes.debugging_service._repairs[repair_id] = RepairResult(
            repair_id=repair_id,
            repository_path=str(repo_a.resolve()),
            initial_execution_id=exec_id,
            current_state=RepairState.SUCCEEDED,
            attempts=[
                RepairAttempt(
                    attempt_number=1,
                    state=RepairState.SUCCEEDED,
                    strategy_used="targeted",
                )
            ],
            total_attempts=1,
            final_verdict=RepairEvaluationVerdict.FIXED,
        )

        wf_resp = client.post(
            "/api/v1/workflows",
            json={
                "repository_id": "org/repo-a",
                "issue_reference": "ISS-A1",
                "requested_by": "spoofed_other_user",
            },
            headers=writer_hdr,
        )
        assert wf_resp.status_code == 201
        wf_data = wf_resp.json()
        wf_id = wf_data["workflow_id"]
        # Requested_by bound to verified actor_id, not caller spoof
        assert wf_data["requested_by"] != "spoofed_other_user"

        # 7. Cross-repo / empty-ACL reads fail with uniform 403 and filtered lists
        for check_path in (
            f"/api/v1/generation/{gen_id}",
            f"/api/v1/generation/{gen_id}/patch",
            "/api/v1/generation/GEN-NONEXISTENT-999",
            f"/api/v1/execution/reports/{exec_id}",
            "/api/v1/execution/reports/exec-nonexistent",
            f"/api/v1/debugging/repair/{repair_id}",
            f"/api/v1/debugging/repair/{repair_id}/history",
            "/api/v1/debugging/repair/rep-nonexistent",
            "/api/v1/reviews/REV-A-1",
            "/api/v1/reviews/REV-A-1/findings",
            "/api/v1/reviews/REV-A-1/report",
            "/api/v1/reviews/REV-NONEXISTENT",
            f"/api/v1/workflows/{wf_id}",
            f"/api/v1/workflows/{wf_id}/context",
            f"/api/v1/workflows/{wf_id}/events",
            "/api/v1/workflows/wf-nonexistent",
        ):
            r = client.get(check_path, headers=admin_hdr)
            assert r.status_code == 403, (
                f"Expected 403 on {check_path}, got {r.status_code}"
            )
            assert r.json()["detail"] == "Access denied or resource not found."

        assert client.get("/api/v1/execution/reports", headers=admin_hdr).json() == []
        assert client.get("/api/v1/debugging/repairs", headers=admin_hdr).json() == []
        assert client.get("/api/v1/reviews", headers=admin_hdr).json() == []
        wf_list_admin = client.get("/api/v1/workflows", headers=admin_hdr).json()
        assert wf_list_admin["items"] == []
        assert wf_list_admin["total"] == 0

        # Authorized reader CAN read all repo_a resources
        for ok_path in (
            f"/api/v1/generation/{gen_id}",
            f"/api/v1/execution/reports/{exec_id}",
            f"/api/v1/debugging/repair/{repair_id}",
            "/api/v1/reviews/REV-A-1",
            f"/api/v1/workflows/{wf_id}",
        ):
            assert client.get(ok_path, headers=reader_hdr).status_code == 200
    finally:
        app.dependency_overrides.pop(get_orchestration_service, None)


def test_bff_approval_without_dummy_token_csrf_403_and_artifact_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify BFF approval flow without fake actor_token, 403 CSRF, & artifact ACLs."""
    idp, vault, _gov, id_store, _svc = _setup_oidc_sandbox(tmp_path, monkeypatch)
    bootstrap_admin = _bootstrap_admin(id_store)

    req_actor_id, _ = _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="bff-writer",
        kc_roles=["requester"],
        repo_perms={"org/repo-a": ["write"]},
    )
    _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="bff-approver",
        kc_roles=["approver"],
        repo_perms={"org/repo-a": ["approve"]},
    )
    _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="bff-operator",
        kc_roles=["operator"],
        repo_perms={"org/repo-a": ["release"]},
    )
    _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="bff-other-repo",
        kc_roles=["requester"],
        repo_perms={"org/repo-b": ["read", "write"]},
    )
    _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="bff-kc-admin",
        kc_roles=["administrator"],
        repo_perms={},
    )

    patch = "--- a/app/main.py\n+++ b/app/main.py\n@@ -1 +1 @@\n-a\n+b\n"
    patch_hash = hashlib.sha256(patch.encode("utf-8")).hexdigest()
    plan_hash = "c" * 64
    review_hash = "d" * 64
    plan_obj = ImplementationPlan(
        id="plan-bff-1",
        objective="Safe change",
        summary="Update app/main.py",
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
                title="Update main",
                description="Update main.py",
                order=1,
                target_files=["app/main.py"],
                change_type=ChangeType.MODIFY,
                verification="pytest",
                addressed_requirements=["REQ-1"],
            )
        ],
        test_plan=TestPlan(existing_tests=["tests/test_main.py"]),
    )
    stored = vault.store_patch_artifact(
        repository_id="org/repo-a",
        candidate_id="rc-bff-1",
        artifact_type=ArtifactType.GENERATED_PATCH,
        patch_content=patch,
        evidence=ArtifactEvidence(
            plan=plan_obj.model_dump(mode="json"),
            generation_result={
                "generation_id": "gen-bff-1",
                "changes": [
                    {"path": "app/main.py", "change_type": "modify", "content": "+b"}
                ],
            },
            authorized_files=["app/main.py"],
            plan_id="plan-bff-1",
            plan_hash=plan_hash,
            generation_id="gen-bff-1",
        ),
        provenance=ArtifactProvenance(
            source_stage="code_generation",
            created_by=req_actor_id,
            provider_type="mock",
        ),
        owner_id=req_actor_id,
    )

    writer_client, writer_csrf = _create_bff_session_client(
        idp, id_store, sub="bff-writer", kc_roles=["requester"]
    )
    approver_client, approver_csrf = _create_bff_session_client(
        idp, id_store, sub="bff-approver", kc_roles=["approver"]
    )
    operator_client, operator_csrf = _create_bff_session_client(
        idp, id_store, sub="bff-operator", kc_roles=["operator"]
    )
    other_client, _ = _create_bff_session_client(
        idp, id_store, sub="bff-other-repo", kc_roles=["requester"]
    )
    kc_admin_client, _ = _create_bff_session_client(
        idp, id_store, sub="bff-kc-admin", kc_roles=["administrator"]
    )

    # Authorized repository directory returns only permitted repos & capability flags
    dir_resp = writer_client.get("/api/v1/repositories")
    assert dir_resp.status_code == 200
    assert dir_resp.json()["repositories"] == [
        {
            "repository_id": "org/repo-a",
            "permissions": ["write"],
            "can_read": True,
            "can_write": True,
            "can_review": True,
            "can_approve": False,
            "can_release": False,
        }
    ]
    assert (
        writer_client.get(
            "/api/v1/repositories", params={"repository_id": "org/repo-b"}
        ).status_code
        == 403
    )

    create_body = {
        "repository_id": "org/repo-a",
        "release_candidate_id": "rc-bff-1",
        "artifact_binding": {
            "patch_hash": patch_hash,
            "plan_id": "plan-bff-1",
            "plan_hash": plan_hash,
            "review_id": "rev-bff-1",
            "review_hash": review_hash,
            "artifact_id": stored.artifact_id,
            "artifact_version": stored.artifact_version,
            "evidence_digest": stored.evidence_digest,
            "target_branch": "main",
        },
        "plan_id": "plan-bff-1",
        "generation_id": "gen-bff-1",
        "review_id": "rev-bff-1",
    }

    # Missing CSRF token -> MUST return 403 Forbidden (NOT 401!)
    no_csrf = writer_client.post("/api/v1/approval/requests", json=create_body)
    assert no_csrf.status_code == 403
    assert "CSRF" in no_csrf.json()["detail"]

    # Wrong CSRF token -> MUST return 403 Forbidden
    bad_csrf = writer_client.post(
        "/api/v1/approval/requests",
        json=create_body,
        headers={"X-CSRF-Token": "wrong-csrf"},
    )
    assert bad_csrf.status_code == 403

    # Disallowed Origin -> MUST return 403 Forbidden
    bad_origin = writer_client.post(
        "/api/v1/approval/requests",
        json=create_body,
        headers={"X-CSRF-Token": writer_csrf, "Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # Spoofed body actor_token alongside BFF cookie is rejected cleanly (401)
    spoof_resp = writer_client.post(
        "/api/v1/approval/requests",
        json={**create_body, "actor_token": "admin_user"},
        headers={"X-CSRF-Token": writer_csrf},
    )
    assert spoof_resp.status_code == 401

    # BFF create WITHOUT any actor_token field succeeds!
    ok_create = writer_client.post(
        "/api/v1/approval/requests",
        json=create_body,
        headers={"X-CSRF-Token": writer_csrf},
    )
    assert ok_create.status_code == 201
    approval_id = ok_create.json()["approval_id"]

    # Artifact inspection endpoint enforces READ ACL & omits raw provenance
    art_resp = approver_client.get(f"/api/v1/approval/requests/{approval_id}/artifact")
    assert art_resp.status_code == 200
    art_data = art_resp.json()
    assert art_data["patch_content"] == patch
    assert art_data["patch_sha256"] == patch_hash
    assert "provenance" not in art_data

    # Cross-repo user and Keycloak ADMIN without repo ACL denied 403
    assert (
        other_client.get(
            f"/api/v1/approval/requests/{approval_id}/artifact"
        ).status_code
        == 403
    )
    assert (
        kc_admin_client.get(
            f"/api/v1/approval/requests/{approval_id}/artifact"
        ).status_code
        == 403
    )

    # BFF approve without dummy actor_token
    ok_decide = approver_client.post(
        f"/api/v1/approval/requests/{approval_id}/decide",
        json={
            "outcome": "approved",
            "comments": "Verified diff",
            "current_patch_hash": patch_hash,
            "current_review_hash": review_hash,
        },
        headers={"X-CSRF-Token": approver_csrf},
    )
    assert ok_decide.status_code == 200

    # BFF dry-run release without dummy actor_token
    ok_release = operator_client.post(
        f"/api/v1/approval/requests/{approval_id}/release",
        json={"dry_run": True},
        headers={"X-CSRF-Token": operator_csrf},
    )
    assert ok_release.status_code == 201
    assert ok_release.json()["dry_run"] is True


def test_admin_directory_and_audit_endpoints_and_disable_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ADMIN-only /auth/users, /auth/audit, and concurrent disable_user."""
    idp, _vault, _gov, id_store, _svc = _setup_oidc_sandbox(tmp_path, monkeypatch)
    bootstrap_admin = _bootstrap_admin(id_store)

    admin_id, admin_tok = _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="dir-admin",
        kc_roles=["administrator"],
        repo_perms={},
    )
    target_id, target_tok = _provision_actor_with_jwt(
        idp,
        id_store,
        bootstrap_admin,
        sub="target-user",
        kc_roles=["user"],
        repo_perms={"org/repo-a": ["read"]},
    )

    client = TestClient(app)
    assert client.get("/api/v1/auth/users").status_code == 401
    assert client.get("/api/v1/auth/audit").status_code == 401
    assert (
        client.get(
            "/api/v1/auth/users", headers={"Authorization": f"Bearer {target_tok}"}
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/auth/audit", headers={"Authorization": f"Bearer {target_tok}"}
        ).status_code
        == 403
    )

    users_resp = client.get(
        "/api/v1/auth/users", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert users_resp.status_code == 200
    assert any(u["actor_id"] == target_id for u in users_resp.json())

    audit_resp = client.get(
        "/api/v1/auth/audit", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert audit_resp.status_code == 200
    assert len(audit_resp.json()) > 0

    # Create BFF sessions for target user then disable concurrently across threads
    session_tokens: list[str] = []
    for i in range(4):
        tok = secrets.token_urlsafe(24)
        session_tokens.append(tok)
        id_store.create_bff_session(
            session_token=tok,
            actor_id=target_id,
            issuer=idp.issuer,
            subject="target-user",
            username="target-user",
            display_name="Target",
            email="target@example.com",
            roles=[],
            csrf_token=f"csrf-{i}",
        )

    admin_identity = UserIdentity(
        actor_id=admin_id,
        username="dir-admin",
        display_name="Dir Admin",
        roles=[ApprovalRole.ADMIN],
        auth_provider="keycloak",
    )

    def _disable_worker(idx: int) -> bool:
        rec = id_store.disable_user(
            admin_identity,
            target_actor_id=target_id,
            reason=f"Concurrent security lock #{idx}",
        )
        return rec.is_disabled

    def _read_session_worker(tok: str) -> Any:
        return id_store.get_bff_session(tok)

    with ThreadPoolExecutor(max_workers=6) as pool:
        dis_futures = [pool.submit(_disable_worker, i) for i in range(4)]
        read_futures = [
            pool.submit(_read_session_worker, tok) for tok in session_tokens
        ]
        assert all(f.result() is True for f in dis_futures)
        for f in read_futures:
            # Must either return None after revocation or valid prior record
            res = f.result()
            assert res is None or res.actor_id == target_id

    # After atomic disable_user completes, zero BFF sessions remain valid
    for tok in session_tokens:
        assert id_store.get_bff_session(tok) is None

    # Disabled user cannot authenticate via JWT anymore
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {target_tok}"}
        ).status_code
        == 401
    )
    # Check AuthorizationEngine helper rejects raw traversal directly
    assert (
        AuthorizationEngine._has_canonical_repo_permission(
            admin_identity, "org/../secret", RepositoryPermission.READ
        )
        is False
    )


def test_persistent_resource_ownership_splice_prevention_and_dashboard_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify persistent SQLite ownership, splice blocking, & scoped dashboard."""
    from backend.app.approval.exceptions import ApprovalError

    fixture_src = Path("agentforge-fixtures/sample-project").resolve()
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    shutil.copytree(fixture_src, repo_a)
    shutil.copytree(fixture_src, repo_b)

    idp, _vault, gov_store, id_store, _svc = _setup_oidc_sandbox(tmp_path, monkeypatch)
    bootstrap_admin = _bootstrap_admin(id_store)

    gen_svc = GenerationService(governance_store=gov_store)
    exec_svc = ExecutionService(
        docker_runner=DockerRunner(
            docker_client=MockDockerClient(available=True, simulated_exit_code=0)
        ),
        generation_service=gen_svc,
        governance_store=gov_store,
    )
    rev_svc = ReviewService(
        generation_service=gen_svc,
        execution_service=exec_svc,
        governance_store=gov_store,
    )
    wf_svc = _build_isolated_workflow_service(
        monkeypatch,
        vault=_vault,
        svc=_svc,
        exec_svc=exec_svc,
        rev_svc=rev_svc,
        repo_map={"org/repo-a": repo_a, "org/repo-b": repo_b},
    )
    monkeypatch.setattr(generation_routes, "generation_service", gen_svc)
    monkeypatch.setattr(execution_routes, "execution_service", exec_svc)
    monkeypatch.setattr(
        debugging_routes.debugging_service, "execution_service", exec_svc
    )
    monkeypatch.setattr(review_routes, "review_service", rev_svc)
    app.dependency_overrides[get_orchestration_service] = lambda: wf_svc

    try:
        _, writer_a_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="dash-user-a",
            kc_roles=["requester"],
            repo_perms={str(repo_a.resolve()): ["write"], "org/repo-a": ["write"]},
        )
        _, writer_b_tok = _provision_actor_with_jwt(
            idp,
            id_store,
            bootstrap_admin,
            sub="dash-user-b",
            kc_roles=["requester"],
            repo_perms={str(repo_b.resolve()): ["write"], "org/repo-b": ["write"]},
        )
        hdr_a = {"Authorization": f"Bearer {writer_a_tok}"}
        hdr_b = {"Authorization": f"Bearer {writer_b_tok}"}

        client = TestClient(app)

        # Unauthenticated dashboard fails 401
        assert client.get("/api/v1/dashboard/summary").status_code == 401
        assert client.get("/api/v1/execution/summaries").status_code == 401

        # Create generation & execution in repo_b, plus workflow in repo_a & repo_b
        gen_b = client.post(
            "/api/v1/generation/create",
            json={
                "repository_path": str(repo_b),
                "title": "Fix verify_token in app/auth.py",
                "description": "Update auth",
            },
            headers=hdr_b,
        )
        assert gen_b.status_code == 200
        gen_b_id = gen_b.json()["generation_id"]

        exec_b = client.post(
            "/api/v1/execution/create",
            json={"repository_path": str(repo_b), "generation_id": gen_b_id},
            headers=hdr_b,
        )
        assert exec_b.status_code == 200
        exec_b_id = exec_b.json()["execution_id"]

        assert (
            client.post(
                "/api/v1/workflows",
                json={
                    "repository_id": "org/repo-a",
                    "issue_reference": "ISS-A-ONLY",
                    "requested_by": "ignored",
                },
                headers=hdr_a,
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/workflows",
                json={
                    "repository_id": "org/repo-b",
                    "issue_reference": "ISS-B-SECRET",
                    "requested_by": "ignored",
                },
                headers=hdr_b,
            ).status_code
            == 201
        )

        # Cross-repo splice blocked on review (repo_a user splicing gen_b or exec_b)
        assert (
            client.post(
                "/api/v1/reviews/create",
                json={
                    "review_id": "REV-SPLICE-1",
                    "repository_path": str(repo_a),
                    "generation_id": gen_b_id,
                },
                headers=hdr_a,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/reviews/create",
                json={
                    "review_id": "REV-SPLICE-2",
                    "repository_path": str(repo_a),
                    "execution_id": exec_b_id,
                },
                headers=hdr_a,
            ).status_code
            == 403
        )

        # Collision protection prevents reassigning resource ownership to another repo
        with pytest.raises(ApprovalError, match="Resource ownership collision"):
            gov_store.record_resource_ownership(
                resource_type="generation",
                resource_id=gen_b_id,
                repository_ref=str(repo_a.resolve()),
            )

        # Simulate service restart (new fresh service instances without RAM cache!)
        restarted_gen_svc = GenerationService()
        monkeypatch.setattr(generation_routes, "generation_service", restarted_gen_svc)
        # Ownership lookup still persists in SQLite -> returns 403 (not 404!) to repo_a
        assert (
            client.get(f"/api/v1/generation/{gen_b_id}", headers=hdr_a).status_code
            == 403
        )

        # Scoped dashboard shows ONLY user A's repos/workflows and hides repo_b entirely
        dash_a = client.get("/api/v1/dashboard/summary", headers=hdr_a)
        assert dash_a.status_code == 200
        d_json = dash_a.json()
        assert d_json["workflow_counts"]["total"] == 1
        assert all(
            w["repository_reference"] != "org/repo-b"
            for w in d_json["recent_workflows"]
        )
        assert d_json["recent_executions"] == []

        # User B's execution summaries omit host workspace_path & internal broker fields
        sum_b = client.get("/api/v1/execution/summaries", headers=hdr_b)
        assert sum_b.status_code == 200
        assert len(sum_b.json()) == 1
        raw_text = sum_b.text
        assert "workspace_metadata" not in raw_text
        assert "workspace_path" not in raw_text
    finally:
        app.dependency_overrides.pop(get_orchestration_service, None)
