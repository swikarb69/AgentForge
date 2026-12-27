"""Regression tests for Final Security Findings Remediation (Phases 1-4).

Covers:
- MEDIUM-1: Authenticated actor + repository ACL enforcement on all 7 GET routes,
  anti-enumeration uniform errors, and shared API-key isolation.
- MEDIUM-2: SqliteArtifactVault.get_artifact strict repository ACL enforcement
  (no empty-dict implicit grants, no privileged-role bypass, explicit ADMIN).
- LOW-3: Deterministic release branches, crash/retry reconciliation across
  branch/commit/PR provider boundaries (Mock and GitHub API), conservative
  failure on ambiguous lookups, and durable failed-release persistence.
- LOW-1: SQLite BEFORE UPDATE / BEFORE DELETE immutability triggers preserving
  legitimate PENDING -> APPROVED -> REVOKED transitions while blocking SQL tampering.
- INFO-1: PatchBuilder.build_diff, PatchApplier.apply_unified_diff, core.diff, and
  Check 13 consistency across trailing newlines, empty files, Unicode, CRLF/LF,
  and malformed diffs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.api.routes import approval as approval_routes
from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.exceptions import (
    ApprovalError,
    ArtifactVaultError,
    ReleaseConflictError,
    ReleaseProviderError,
    RepositoryPermissionError,
)
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import (
    LocalTestIdentityProvider,
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.models import (
    ApprovalRole,
    ApprovalStatus,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.readiness import ReadinessStatus, ReleaseReadinessEngine
from backend.app.approval.release_models import ReleaseStatus
from backend.app.approval.release_provider import (
    GitHubReleaseProvider,
    MockReleaseProvider,
)
from backend.app.approval.service import ApprovalService
from backend.app.core.config import settings
from backend.app.core.diff import DiffParseError, apply_file_hunks, parse_unified_diff
from backend.app.execution.patch_applier import PatchApplier
from backend.app.generation.models import (
    FileContext,
    GeneratedFileChange,
    SourceContext,
)
from backend.app.generation.patch import PatchBuilder
from backend.app.main import app
from backend.app.planning.models import ChangeType

PATCH_SIMPLE = "--- a/src/mod.py\n+++ b/src/mod.py\n@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _make_actors_for_repo(repo_id: str, prefix: str = "a") -> dict[str, UserIdentity]:
    return {
        "requester": UserIdentity(
            actor_id=f"{prefix}_req",
            username=f"{prefix}_req",
            display_name="Requester",
            roles=[ApprovalRole.REQUESTER],
            repository_permissions={repo_id: [RepositoryPermission.WRITE.value]},
        ),
        "approver": UserIdentity(
            actor_id=f"{prefix}_appr",
            username=f"{prefix}_appr",
            display_name="Approver",
            roles=[ApprovalRole.APPROVER],
            repository_permissions={repo_id: [RepositoryPermission.APPROVE.value]},
        ),
        "operator": UserIdentity(
            actor_id=f"{prefix}_rel",
            username=f"{prefix}_rel",
            display_name="Operator",
            roles=[ApprovalRole.RELEASE_OPERATOR],
            repository_permissions={repo_id: [RepositoryPermission.RELEASE.value]},
        ),
        "reader": UserIdentity(
            actor_id=f"{prefix}_read",
            username=f"{prefix}_read",
            display_name="Reader",
            roles=[ApprovalRole.REVIEWER],
            repository_permissions={repo_id: [RepositoryPermission.READ.value]},
        ),
    }


def _store_verified_artifact(
    vault: SqliteArtifactVault,
    *,
    repo_id: str,
    candidate_id: str,
    owner_id: str,
    allowed_readers: list[str],
    patch_content: str = PATCH_SIMPLE,
) -> tuple[str, int, str, str]:
    patch_hash = _sha256(patch_content)
    stored = vault.store_patch_artifact(
        repository_id=repo_id,
        candidate_id=candidate_id,
        patch_content=patch_content,
        evidence={
            "plan": {
                "plan_id": f"plan-{candidate_id}",
                "files_to_modify": [{"path": "src/mod.py"}],
                "files_to_create": [],
                "tasks": [],
            },
            "generation_result": {
                "generation_id": f"gen-{candidate_id}",
                "status": "validated",
                "changes": [{"path": "src/mod.py", "change_type": "modify"}],
            },
            "authorized_files": ["src/mod.py"],
            "plan_id": f"plan-{candidate_id}",
            "generation_id": f"gen-{candidate_id}",
        },
        owner_id=owner_id,
        allowed_readers=allowed_readers,
    )
    return (
        stored.artifact_id,
        stored.artifact_version,
        stored.evidence_digest,
        patch_hash,
    )


def _create_approved_candidate(
    svc: ApprovalService,
    *,
    repo_id: str,
    candidate_id: str,
    actors: dict[str, UserIdentity],
    patch_content: str = PATCH_SIMPLE,
) -> tuple[str, str]:
    art_id, art_ver, ev_digest, patch_hash = _store_verified_artifact(
        svc.artifact_vault,
        repo_id=repo_id,
        candidate_id=candidate_id,
        owner_id=actors["requester"].actor_id,
        allowed_readers=[actors["approver"].actor_id, actors["operator"].actor_id],
        patch_content=patch_content,
    )
    review_hash = _sha256(f"rev-{candidate_id}:completed:0")
    req = svc.create_approval_request(
        actor=actors["requester"],
        repository_id=repo_id,
        release_candidate_id=candidate_id,
        artifact_binding=ArtifactBinding(
            patch_hash=patch_hash,
            plan_id=f"plan-{candidate_id}",
            review_id=f"rev-{candidate_id}",
            review_hash=review_hash,
            artifact_id=art_id,
            artifact_version=art_ver,
            evidence_digest=ev_digest,
            target_branch="main",
        ),
        plan_id=f"plan-{candidate_id}",
        generation_id=f"gen-{candidate_id}",
    )
    svc.submit_decision(
        actor=actors["approver"],
        approval_id=req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="Looks good",
        current_patch_hash=patch_hash,
        current_review_hash=review_hash,
    )
    return req.approval_id, patch_hash


# =============================================================================
# MEDIUM-1: Authenticated Read Endpoints & Anti-Enumeration
# =============================================================================


@pytest.mark.anyio
async def test_read_endpoints_require_auth_and_enforce_repo_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify every approval/release GET route authenticates and isolates repos."""
    db_path = tmp_path / "gov_reads.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(db_path=db_path, vault=vault)
    id_provider = LocalTestIdentityProvider(populate_defaults=False)

    actors_a = _make_actors_for_repo("org/repo-a", prefix="a")
    actors_b = _make_actors_for_repo("org/repo-b", prefix="b")
    admin_user = UserIdentity(
        actor_id="sys_admin",
        username="sys_admin",
        display_name="System Admin",
        roles=[ApprovalRole.ADMIN],
        repository_permissions={},
    )
    no_perm_user = UserIdentity(
        actor_id="empty_user",
        username="empty_user",
        display_name="Empty User",
        roles=[ApprovalRole.REVIEWER],
        repository_permissions={},
    )

    for identity_map in (actors_a, actors_b):
        for ident in identity_map.values():
            id_provider.register_user(ident)
    id_provider.register_user(admin_user)
    id_provider.register_user(no_perm_user)

    svc = ApprovalService(
        identity_provider=id_provider,
        artifact_vault=vault,
        governance_store=gov_store,
        release_provider=MockReleaseProvider(),
    )

    appr_a, _ = _create_approved_candidate(
        svc, repo_id="org/repo-a", candidate_id="rc-a1", actors=actors_a
    )
    appr_b, _ = _create_approved_candidate(
        svc, repo_id="org/repo-b", candidate_id="rc-b1", actors=actors_b
    )
    rel_a = await svc.execute_release(
        actor=actors_a["operator"],
        approval_id=appr_a,
        patch_content=PATCH_SIMPLE,
    )
    rel_b = await svc.execute_release(
        actor=actors_b["operator"],
        approval_id=appr_b,
        patch_content=PATCH_SIMPLE,
    )

    monkeypatch.setattr(approval_routes, "approval_service", svc)
    monkeypatch.setattr(settings, "API_KEY", None)
    client = TestClient(app)

    single_target_routes = [
        f"/api/v1/approval/requests/{appr_b}",
        f"/api/v1/approval/requests/{appr_b}/readiness",
        f"/api/v1/approval/requests/{appr_b}/audit",
        f"/api/v1/approval/requests/{appr_b}/audit/verify",
        f"/api/v1/approval/releases/{rel_b.release_id}",
    ]
    missing_routes = [
        "/api/v1/approval/requests/nonexistent-approval-id",
        "/api/v1/approval/requests/nonexistent-approval-id/readiness",
        "/api/v1/approval/requests/nonexistent-approval-id/audit",
        "/api/v1/approval/requests/nonexistent-approval-id/audit/verify",
        "/api/v1/approval/releases/nonexistent-release-id",
    ]
    all_routes = [
        "/api/v1/approval/requests",
        "/api/v1/approval/releases",
        *single_target_routes,
    ]

    # 1. Missing, malformed, conflicting tokens rejected on ALL 7 routes with 401
    for path in all_routes:
        assert client.get(path).status_code == 401
        assert (
            client.get(path, headers={"Authorization": "Basic xyz"}).status_code == 401
        )
        assert (
            client.get(path, headers={"Authorization": "Bearer   "}).status_code == 401
        )
        assert (
            client.get(
                path,
                headers={"Authorization": "Bearer a_read", "X-Actor-Token": "b_read"},
            ).status_code
            == 401
        )

    # 2. Shared global API key does NOT bypass per-repository actor authorization
    shared_key = "shared-global-secret"
    monkeypatch.setattr(settings, "API_KEY", shared_key)
    assert (
        client.get(
            f"/api/v1/approval/requests/{appr_b}",
            headers={"X-API-Key": shared_key},
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/api/v1/approval/requests/{appr_b}",
            headers={"X-API-Key": shared_key, "Authorization": "Bearer a_read"},
        ).status_code
        == 403
    )

    # 3. Cross-repo vs nonexistent returns IDENTICAL 403 detail (anti-enumeration)
    for forbidden_path, unknown_path in zip(
        single_target_routes, missing_routes, strict=True
    ):
        headers = {"Authorization": "Bearer a_read", "X-API-Key": shared_key}
        resp_forbidden = client.get(forbidden_path, headers=headers)
        resp_unknown = client.get(unknown_path, headers=headers)
        assert resp_forbidden.status_code == 403
        assert resp_unknown.status_code == 403
        assert resp_forbidden.json() == resp_unknown.json()

    # 4. Authorized reader can read all 7 endpoints via Bearer / X-Actor-Token;
    #    query-string ?actor_token= MUST NOT authenticate.
    headers_a = {"Authorization": "Bearer a_read", "X-API-Key": shared_key}
    for path in all_routes:
        resp_q = client.get(
            path,
            params={"actor_token": "a_read"},
            headers={"X-API-Key": shared_key},
        )
        assert resp_q.status_code == 401

    assert (
        client.get(f"/api/v1/approval/requests/{appr_a}", headers=headers_a).status_code
        == 200
    )
    r_readiness = client.get(
        f"/api/v1/approval/requests/{appr_a}/readiness", headers=headers_a
    )
    assert r_readiness.status_code == 200
    assert r_readiness.json()["status"] == ReadinessStatus.READY.value

    assert (
        client.get(
            f"/api/v1/approval/requests/{appr_a}/audit",
            headers={"X-Actor-Token": "a_read", "X-API-Key": shared_key},
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/v1/approval/requests/{appr_a}/audit/verify",
            headers={"X-Actor-Token": "a_read", "X-API-Key": shared_key},
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/v1/approval/releases/{rel_a.release_id}", headers=headers_a
        ).status_code
        == 200
    )

    # 5. List endpoints filter to authorized repos & block unauthorized repo query
    list_req_a = client.get("/api/v1/approval/requests", headers=headers_a)
    assert list_req_a.status_code == 200
    assert [item["repository_id"] for item in list_req_a.json()] == ["org/repo-a"]

    list_rel_a = client.get("/api/v1/approval/releases", headers=headers_a)
    assert list_rel_a.status_code == 200
    assert [item["repository_id"] for item in list_rel_a.json()] == ["org/repo-a"]

    assert (
        client.get(
            "/api/v1/approval/requests",
            params={"repository_id": "org/repo-b"},
            headers=headers_a,
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/approval/releases",
            params={"repository_id": "org/repo-b"},
            headers=headers_a,
        ).status_code
        == 403
    )

    # Empty-permissions reviewer sees empty lists
    empty_headers = {
        "Authorization": "Bearer empty_user",
        "X-API-Key": shared_key,
    }
    assert client.get("/api/v1/approval/requests", headers=empty_headers).json() == []
    assert client.get("/api/v1/approval/releases", headers=empty_headers).json() == []

    # 6. Explicit ADMIN role accesses across repositories
    admin_headers = {"Authorization": "Bearer sys_admin", "X-API-Key": shared_key}
    all_reqs = client.get("/api/v1/approval/requests", headers=admin_headers)
    assert all_reqs.status_code == 200
    assert {item["repository_id"] for item in all_reqs.json()} == {
        "org/repo-a",
        "org/repo-b",
    }
    assert (
        client.get(
            f"/api/v1/approval/releases/{rel_b.release_id}", headers=admin_headers
        ).status_code
        == 200
    )


# =============================================================================
# MEDIUM-2: Vault Repository Permission Enforcement
# =============================================================================


def test_vault_enforces_explicit_repository_permissions(tmp_path: Path) -> None:
    """Empty perms or privileged roles without repo ACL cannot read vault artifacts."""
    vault = SqliteArtifactVault(db_path=tmp_path / "vault_acl.db")
    art_id, _, _, patch_hash = _store_verified_artifact(
        vault,
        repo_id="org/target-repo",
        candidate_id="rc-acl-1",
        owner_id="owner_no_perms",
        allowed_readers=["priv_approver_no_perms", "priv_rel_no_perms"],
    )

    # 1. Empty permissions (even if owner_id matches!) -> rejected
    owner_empty = UserIdentity(
        actor_id="owner_no_perms",
        username="owner",
        display_name="Owner",
        roles=[ApprovalRole.REQUESTER],
        repository_permissions={},
    )
    with pytest.raises(RepositoryPermissionError):
        vault.get_artifact(
            repository_id="org/target-repo",
            artifact_id=art_id,
            expected_patch_hash=patch_hash,
            actor=owner_empty,
        )

    # 2. Missing target repo (permission only for another repo) -> rejected
    other_repo_user = UserIdentity(
        actor_id="other_user",
        username="other",
        display_name="Other",
        roles=[ApprovalRole.REVIEWER],
        repository_permissions={"org/other-repo": [RepositoryPermission.READ.value]},
    )
    with pytest.raises(RepositoryPermissionError):
        vault.get_artifact(
            repository_id="org/target-repo",
            artifact_id=art_id,
            actor=other_repo_user,
        )

    # 3. Privileged roles (APPROVER / RELEASE_OPERATOR) WITHOUT repo ACL -> rejected
    priv_approver = UserIdentity(
        actor_id="priv_approver_no_perms",
        username="priv_appr",
        display_name="Priv Approver",
        roles=[ApprovalRole.APPROVER],
        repository_permissions={},
    )
    priv_operator = UserIdentity(
        actor_id="priv_rel_no_perms",
        username="priv_rel",
        display_name="Priv Release Op",
        roles=[ApprovalRole.RELEASE_OPERATOR],
        repository_permissions={"org/other-repo": [RepositoryPermission.RELEASE.value]},
    )
    for priv_actor in (priv_approver, priv_operator):
        with pytest.raises(RepositoryPermissionError):
            vault.get_artifact(
                repository_id="org/target-repo",
                artifact_id=art_id,
                actor=priv_actor,
            )

    # 4. Cross-repository artifact ID lookup with wrong repository_id rejects
    with pytest.raises(ArtifactVaultError):
        vault.get_artifact(
            repository_id="org/other-repo",
            artifact_id=art_id,
            actor=other_repo_user,
        )

    # 5. Explicit READ permission succeeds
    reader = UserIdentity(
        actor_id="repo_reader",
        username="repo_reader",
        display_name="Repo Reader",
        roles=[ApprovalRole.REVIEWER],
        repository_permissions={"org/target-repo": [RepositoryPermission.READ.value]},
    )
    rec = vault.get_artifact(
        repository_id="org/target-repo",
        artifact_id=art_id,
        expected_patch_hash=patch_hash,
        actor=reader,
    )
    assert rec.artifact_id == art_id

    # 6. Explicit RELEASE permission (inherits READ via hierarchy) succeeds
    rel_perms = {"org/target-repo": [RepositoryPermission.RELEASE.value]}
    rel_op = UserIdentity(
        actor_id="repo_releaser",
        username="repo_releaser",
        display_name="Repo Releaser",
        roles=[ApprovalRole.RELEASE_OPERATOR],
        repository_permissions=rel_perms,
    )
    assert (
        vault.get_artifact(
            repository_id="org/target-repo",
            artifact_id=art_id,
            actor=rel_op,
        ).artifact_id
        == art_id
    )

    # 7. System-level ADMIN policy succeeds
    admin = UserIdentity(
        actor_id="sys_admin",
        username="sys_admin",
        display_name="System Admin",
        roles=[ApprovalRole.ADMIN],
        repository_permissions={},
    )
    assert (
        vault.get_artifact(
            repository_id="org/target-repo",
            artifact_id=art_id,
            actor=admin,
        ).artifact_id
        == art_id
    )


# =============================================================================
# LOW-3: Duplicate PR Recovery & Failed Release Persistence
# =============================================================================


@pytest.mark.anyio
async def test_crash_recovery_avoids_duplicate_commits_and_prs_mock(
    tmp_path: Path,
) -> None:
    """Recovering after PR failure or crash never duplicates commits or PRs."""
    db_path = tmp_path / "recovery_mock.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(
        db_path=db_path, vault=vault, lease_ttl_seconds=0.01
    )
    actors = _make_actors_for_repo("org/repo-rec")
    provider = MockReleaseProvider(failure_mode="pr_failed")

    svc = ApprovalService(
        artifact_vault=vault,
        governance_store=gov_store,
        release_provider=provider,
    )
    appr_id, _ = _create_approved_candidate(
        svc, repo_id="org/repo-rec", candidate_id="rc-rec-1", actors=actors
    )

    # Attempt 1: branch+commit succeed, then PR fails -> FAILED record saved
    with pytest.raises(
        ReleaseProviderError, match="Simulated pull request creation failure"
    ):
        await svc.execute_release(
            actor=actors["operator"],
            approval_id=appr_id,
            patch_content=PATCH_SIMPLE,
        )

    assert len(provider.commits["org/repo-rec"]) == 1
    assert len(provider.pull_requests.get("org/repo-rec", {})) == 0
    failed_records = svc.list_releases(
        repository_id="org/repo-rec", status=ReleaseStatus.FAILED
    )
    assert len(failed_records) == 1
    failed_id = failed_records[0].release_id

    # Restart simulation: fresh store/service sees persisted FAILED record
    restarted_vault = SqliteArtifactVault(db_path=db_path)
    restarted_store = SqliteGovernanceStore(db_path=db_path, vault=restarted_vault)
    provider.failure_mode = None
    restarted_svc = ApprovalService(
        artifact_vault=restarted_vault,
        governance_store=restarted_store,
        release_provider=provider,
    )
    persisted_failed = restarted_svc.get_release(failed_id)
    assert persisted_failed is not None
    assert persisted_failed.status == ReleaseStatus.FAILED
    assert persisted_failed.release_branch is not None

    # Attempt 2: reconciles remote branch/commit -> creates PR once
    recovered = await restarted_svc.execute_release(
        actor=actors["operator"],
        approval_id=appr_id,
        patch_content=PATCH_SIMPLE,
    )
    assert recovered.status == ReleaseStatus.SUCCEEDED
    assert recovered.release_branch == persisted_failed.release_branch
    assert len(provider.commits["org/repo-rec"]) == 1
    assert len(provider.pull_requests["org/repo-rec"]) == 1

    # Case 2: Process crashes AFTER PR created, BEFORE complete_release persisted
    db_path_2 = tmp_path / "recovery_after_pr.db"
    vault2 = SqliteArtifactVault(db_path=db_path_2)
    gov2 = SqliteGovernanceStore(db_path=db_path_2, vault=vault2)
    provider2 = MockReleaseProvider()

    class _CrashBeforeCompleteStore(SqliteGovernanceStore):
        def complete_release(self, **kwargs: Any) -> None:
            raise ReleaseConflictError("Simulated crash before persisting completion")

    crashing_store = _CrashBeforeCompleteStore(
        db_path=db_path_2, vault=vault2, lease_ttl_seconds=0.01
    )
    svc2 = ApprovalService(
        artifact_vault=vault2,
        governance_store=crashing_store,
        release_provider=provider2,
    )
    rel_actors = _make_actors_for_repo("org/repo-rec2")
    appr_id_2, _ = _create_approved_candidate(
        svc2, repo_id="org/repo-rec2", candidate_id="rc-rec-2", actors=rel_actors
    )
    with pytest.raises(
        ReleaseConflictError, match="Simulated crash before persisting completion"
    ):
        await svc2.execute_release(
            actor=rel_actors["operator"],
            approval_id=appr_id_2,
            patch_content=PATCH_SIMPLE,
        )
    assert len(provider2.pull_requests["org/repo-rec2"]) == 1
    assert len(provider2.commits["org/repo-rec2"]) == 1

    # Wait for stale lease expiration after process crash before recovery
    await anyio.sleep(0.02)

    # Ambiguous lookup failure must fail conservatively
    provider2.failure_mode = "pr_lookup_failed"
    recover_svc2 = ApprovalService(
        artifact_vault=SqliteArtifactVault(db_path=db_path_2),
        governance_store=gov2,
        release_provider=provider2,
    )
    with pytest.raises(
        ReleaseProviderError, match="Simulated remote PR lookup failure"
    ):
        await recover_svc2.execute_release(
            actor=rel_actors["operator"],
            approval_id=appr_id_2,
            patch_content=PATCH_SIMPLE,
        )

    # Normal lookup recovers existing PR without creating any second commit or PR
    provider2.failure_mode = None
    reconciled = await recover_svc2.execute_release(
        actor=rel_actors["operator"],
        approval_id=appr_id_2,
        patch_content=PATCH_SIMPLE,
    )
    assert reconciled.status == ReleaseStatus.SUCCEEDED
    assert len(provider2.commits["org/repo-rec2"]) == 1
    assert len(provider2.pull_requests["org/repo-rec2"]) == 1
    assert reconciled.pull_request is not None
    assert reconciled.pull_request.pr_number == 101


@pytest.mark.anyio
async def test_github_provider_recovery_reconciles_existing_branch_commit_and_pr(
    tmp_path: Path,
) -> None:
    """GitHub recovery verifies tree SHA and reconciles PR without duplicate writes."""
    db_path = tmp_path / "github_recovery.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov = SqliteGovernanceStore(db_path=db_path, vault=vault)
    actors = _make_actors_for_repo("octocat/hello")

    old_bytes = b"x = 1\n"
    old_blob_sha = hashlib.sha1(
        f"blob {len(old_bytes)}\x00".encode("ascii") + old_bytes,
        usedforsecurity=False,
    ).hexdigest()
    new_bytes = b"x = 2\n"
    blob_sha = hashlib.sha1(
        f"blob {len(new_bytes)}\x00".encode("ascii") + new_bytes,
        usedforsecurity=False,
    ).hexdigest()

    post_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        method = request.method
        if method == "POST":
            post_calls.append(url)
            return httpx.Response(500, json={"message": "Must not duplicate writes"})
        if method == "GET" and url.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base_sha_111"}})
        if method == "GET" and "/git/ref/heads/agentforge/" in url:
            return httpx.Response(200, json={"object": {"sha": "head_sha_222"}})
        if method == "GET" and url.endswith("/git/commits/base_sha_111"):
            return httpx.Response(
                200, json={"tree": {"sha": "base_tree_000"}, "parents": []}
            )
        if method == "GET" and url.endswith("/git/trees/base_tree_000?recursive=1"):
            base_tree = [{"path": "src/mod.py", "type": "blob", "sha": old_blob_sha}]
            return httpx.Response(200, json={"tree": base_tree, "truncated": False})
        if method == "GET" and url.endswith("/git/commits/head_sha_222"):
            return httpx.Response(
                200,
                json={
                    "tree": {"sha": "tree_sha_333"},
                    "parents": [{"sha": "base_sha_111"}],
                },
            )
        if method == "GET" and "/contents/src/mod.py" in url:
            b64 = base64.b64encode(old_bytes).decode("ascii")
            return httpx.Response(200, json={"encoding": "base64", "content": b64})
        if method == "GET" and url.endswith("/git/trees/tree_sha_333?recursive=1"):
            tree_payload = [{"path": "src/mod.py", "type": "blob", "sha": blob_sha}]
            return httpx.Response(200, json={"tree": tree_payload, "truncated": False})
        if method == "GET" and "/pulls?" in url:
            branch = url.split("head=octocat:")[1].split("&")[0]
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 77,
                        "title": "Release Candidate: rc-gh-1",
                        "body": "Existing PR",
                        "head": {"ref": branch},
                        "base": {"ref": "main"},
                        "html_url": "https://github.com/octocat/hello/pull/77",
                        "merged": False,
                        "state": "open",
                    }
                ],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    mock_tok = "dummy-test-credential"  # noqa: S105
    gh_provider = GitHubReleaseProvider(token=mock_tok, transport=transport)

    svc = ApprovalService(
        artifact_vault=vault,
        governance_store=gov,
        release_provider=gh_provider,
    )
    appr_id, patch_hash = _create_approved_candidate(
        svc, repo_id="octocat/hello", candidate_id="rc-gh-1", actors=actors
    )
    det_digest = hashlib.sha256(
        f"octocat/hello:{appr_id}:{patch_hash}".encode()
    ).hexdigest()[:10]
    branch_name = f"agentforge/rc-rc-gh-1-{det_digest}"
    res = gov.reserve_release(
        repository_id="octocat/hello",
        approval_id=appr_id,
        candidate_id="rc-gh-1",
        dry_run=False,
        patch_hash=patch_hash,
        artifact_id=None,
        idempotency_key=None,
        release_branch=branch_name,
    )
    gov.fail_release(
        release_id=res.release_id,
        lease_owner=res.lease_owner,
        error_message="Simulated prior crash after PR",
    )

    reconciled = await svc.execute_release(
        actor=actors["operator"],
        approval_id=appr_id,
        patch_content=PATCH_SIMPLE,
    )
    assert reconciled.status == ReleaseStatus.SUCCEEDED
    assert reconciled.commit_sha == "head_sha_222"
    assert reconciled.pull_request is not None
    assert reconciled.pull_request.pr_number == 77
    assert post_calls == []


@pytest.mark.anyio
async def test_failed_release_persists_with_redacted_error_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed releases persist to disk, redact secrets, and remain queryable."""
    db_path = tmp_path / "failed_persist.db"
    id_provider = LocalTestIdentityProvider(populate_defaults=False)
    actors = _make_actors_for_repo("org/fail-repo")
    for ident in actors.values():
        id_provider.register_user(ident)

    leaked_pat = "ghp_secretTokenValue1234567890abcd"  # noqa: S105
    leaked_bearer = "abcdefghijklmnopqrstuv"

    class _SecretLeakingFailProvider(MockReleaseProvider):
        async def create_branch(
            self, repository_id: str, base_branch: str, new_branch: str
        ) -> str:
            raise RuntimeError(
                f"Upstream error with {leaked_pat} and Bearer {leaked_bearer}"
            )

    vault1 = SqliteArtifactVault(db_path=db_path)
    gov1 = SqliteGovernanceStore(db_path=db_path, vault=vault1)
    svc1 = ApprovalService(
        identity_provider=id_provider,
        artifact_vault=vault1,
        governance_store=gov1,
        release_provider=_SecretLeakingFailProvider(),
    )
    appr_id, _ = _create_approved_candidate(
        svc1, repo_id="org/fail-repo", candidate_id="rc-fail-1", actors=actors
    )

    with pytest.raises(ReleaseProviderError, match="Upstream error"):
        await svc1.execute_release(
            actor=actors["operator"],
            approval_id=appr_id,
            patch_content=PATCH_SIMPLE,
        )

    # Simulate process restart with new SQLite handles
    vault2 = SqliteArtifactVault(db_path=db_path)
    gov2 = SqliteGovernanceStore(db_path=db_path, vault=vault2)
    svc2 = ApprovalService(
        identity_provider=id_provider,
        artifact_vault=vault2,
        governance_store=gov2,
        release_provider=MockReleaseProvider(),
    )
    failed_list = svc2.list_releases(
        repository_id="org/fail-repo", status=ReleaseStatus.FAILED
    )
    assert len(failed_list) == 1
    failed_rec = failed_list[0]
    assert failed_rec.status == ReleaseStatus.FAILED
    assert leaked_pat not in (failed_rec.error_message or "")
    assert leaked_bearer not in (failed_rec.error_message or "")

    monkeypatch.setattr(approval_routes, "approval_service", svc2)
    client = TestClient(app)
    api_resp = client.get(
        f"/api/v1/approval/releases/{failed_rec.release_id}",
        headers={"Authorization": f"Bearer {actors['reader'].actor_id}"},
    )
    assert api_resp.status_code == 200
    body = api_resp.json()
    assert body["status"] == ReleaseStatus.FAILED.value
    assert leaked_pat not in json.dumps(body)


# =============================================================================
# LOW-1: SQLite Database-Level Binding Immutability Triggers
# =============================================================================


def test_sqlite_triggers_block_binding_tampering_while_allowing_transitions(
    tmp_path: Path,
) -> None:
    """Direct SQL tampering fails; legitimate APPROVED -> REVOKED still works."""
    db_path = tmp_path / "immutable_triggers.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov = SqliteGovernanceStore(db_path=db_path, vault=vault)
    svc = ApprovalService(artifact_vault=vault, governance_store=gov)
    actors = _make_actors_for_repo("org/trig-repo")

    appr_id, _ = _create_approved_candidate(
        svc, repo_id="org/trig-repo", candidate_id="rc-trig-1", actors=actors
    )

    tamper_queries = [
        (
            "UPDATE approval_requests SET patch_hash = ? WHERE approval_id = ?",
            "deadbeef" * 8,
        ),
        (
            "UPDATE approval_requests SET artifact_id = ? WHERE approval_id = ?",
            "art-forged-123",
        ),
        (
            "UPDATE approval_requests SET binding_seal = ? WHERE approval_id = ?",
            "cafebabe" * 8,
        ),
        (
            "UPDATE approval_requests SET repository_id = ? WHERE approval_id = ?",
            "org/evil-repo",
        ),
        (
            "UPDATE approval_requests SET release_candidate_id = ? "
            "WHERE approval_id = ?",
            "rc-forged",
        ),
    ]

    conn = sqlite3.connect(str(db_path))
    try:
        for sql, bad_val in tamper_queries:
            with pytest.raises(
                sqlite3.DatabaseError, match="Immutable approval binding"
            ):
                conn.execute(sql, (bad_val, appr_id))

        with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
            conn.execute(
                "DELETE FROM approval_requests WHERE approval_id = ?", (appr_id,)
            )
    finally:
        conn.close()

    # Legitimate workflow transition (APPROVED -> REVOKED) still succeeds
    revoked = svc.revoke_approval(
        actor=actors["approver"],
        approval_id=appr_id,
        reason="Post-approval regression discovered",
    )
    assert revoked.status == ApprovalStatus.REVOKED


# =============================================================================
# INFO-1: PatchBuilder, PatchApplier, core.diff & Check 13 Consistency
# =============================================================================


@pytest.mark.parametrize(
    ("change_type", "old_exists", "old_text", "new_text"),
    [
        (ChangeType.MODIFY, True, "line1\nline2\n", "line1\nline2_mod\n"),
        (ChangeType.MODIFY, True, "line1\nline2", "line1\nline2_mod"),
        (ChangeType.MODIFY, True, "line1\nline2", "line1\nline2\n"),
        (ChangeType.MODIFY, True, "line1\nline2\n", "line1\nline2"),
        (ChangeType.MODIFY, True, "top\nmid\nbot", "top_new\nmid\nbot"),
        (ChangeType.MODIFY, True, "", "first_line"),
        (ChangeType.MODIFY, True, "", "first_line\n"),
        (ChangeType.MODIFY, True, "nonempty\n", ""),
        (ChangeType.MODIFY, True, "héllo 🌍\nline2", "héllo 🌍\nline2 ✓"),
        (ChangeType.MODIFY, True, "a\r\nb\r\n", "a\r\nc\r\n"),
        (ChangeType.MODIFY, True, "a\r\nb", "a\r\nc"),
        (ChangeType.CREATE, False, "", "created_line\nsecond_line\n"),
        (ChangeType.CREATE, False, "", "created_no_newline"),
        (ChangeType.CREATE, False, "", ""),
    ],
)
def test_patch_builder_applier_and_check13_roundtrip_consistency(
    tmp_path: Path,
    change_type: ChangeType,
    old_exists: bool,
    old_text: str,
    new_text: str,
) -> None:
    """PatchBuilder, PatchApplier, apply_file_hunks, and Check 13 stay consistent."""
    target_rel = "src/sample.py"
    context = SourceContext(
        repository_path=str(tmp_path),
        target_files=(
            {
                target_rel: FileContext(
                    path=target_rel,
                    change_type=change_type,
                    original_content=old_text,
                    original_hash=_sha256(old_text) if old_exists else None,
                    size_bytes=len(old_text.encode("utf-8")),
                    exists=old_exists,
                )
            }
            if old_exists
            else {}
        ),
    )
    change = GeneratedFileChange(
        path=target_rel,
        change_type=change_type,
        content=new_text,
    )

    builder = PatchBuilder()
    diff_text = builder.build_diff(change, context)
    assert diff_text, "Diff must not be empty for distinct old/new contents"

    # 1. Check 13 / core.diff strictly parses the generated diff
    parsed = parse_unified_diff(diff_text, allow_deletes=True, allow_binary=False)
    assert list(parsed.paths) == [target_rel]

    # 2. apply_file_hunks reconstructs exact expected text (normalizing CRLF -> LF)
    expected_output = new_text.replace("\r\n", "\n")
    reconstructed = apply_file_hunks(old_text if old_exists else None, parsed.files[0])
    assert reconstructed == expected_output

    # 3. Sandbox PatchApplier produces identical bytes on disk
    ws = tmp_path / "ws"
    ws.mkdir()
    dest = ws / target_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if old_exists:
        dest.write_bytes(old_text.encode("utf-8"))

    applier = PatchApplier()
    res = applier.apply_unified_diff(ws, diff_text)
    assert res.success, f"PatchApplier failed: {res.errors}"
    assert dest.read_text(encoding="utf-8") == expected_output

    # 4. ReleaseReadinessEngine Check 13 accepts diff under matching evidence
    vault = SqliteArtifactVault(db_path=tmp_path / "check13.db")
    stored = vault.store_patch_artifact(
        repository_id="org/check13-repo",
        candidate_id="rc-c13",
        patch_content=diff_text,
        evidence={
            "plan": {
                "plan_id": "plan-c13",
                "files_to_modify": (
                    [{"path": target_rel}] if change_type == ChangeType.MODIFY else []
                ),
                "files_to_create": (
                    [{"path": target_rel}] if change_type == ChangeType.CREATE else []
                ),
                "tasks": [],
            },
            "generation_result": {
                "generation_id": "gen-c13",
                "status": "validated",
                "changes": [{"path": target_rel, "change_type": change_type.value}],
            },
            "authorized_files": [target_rel],
            "plan_id": "plan-c13",
            "generation_id": "gen-c13",
        },
        owner_id="req",
        allowed_readers=["appr"],
    )
    gov = SqliteGovernanceStore(db_path=tmp_path / "check13.db", vault=vault)
    svc = ApprovalService(artifact_vault=vault, governance_store=gov)
    actors = _make_actors_for_repo("org/check13-repo")
    req = svc.create_approval_request(
        actor=actors["requester"],
        repository_id="org/check13-repo",
        release_candidate_id="rc-c13",
        artifact_binding=ArtifactBinding(
            patch_hash=_sha256(diff_text),
            plan_id="plan-c13",
            review_id="rev-c13",
            review_hash=_sha256("rev-c13:completed:0"),
            artifact_id=stored.artifact_id,
            artifact_version=stored.artifact_version,
            evidence_digest=stored.evidence_digest,
            target_branch="main",
        ),
        plan_id="plan-c13",
        generation_id="gen-c13",
    )
    svc.submit_decision(
        actor=actors["approver"],
        approval_id=req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        current_patch_hash=_sha256(diff_text),
        current_review_hash=_sha256("rev-c13:completed:0"),
    )
    report = ReleaseReadinessEngine(artifact_vault=vault).evaluate(
        request=svc.get_approval_request(req.approval_id)
    )
    assert report.is_release_ready, f"Blocking reasons: {report.blocking_reasons}"


def test_malformed_diffs_fail_closed_everywhere(tmp_path: Path) -> None:
    """Malformed, truncated, NUL-byte, and hunk-count diffs fail closed."""
    malformed_cases = [
        "not a diff at all",
        "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,2 @@\n-only_one_line\n+one\n",
        "--- a/src/a.py\n+++ b/src/a.py\n",
        "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,1 +1,1 @@\n-a\n+b\x00\n",
    ]
    ws = tmp_path / "ws_malformed"
    ws.mkdir()
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("a\n", encoding="utf-8")
    applier = PatchApplier()

    for bad_diff in malformed_cases:
        with pytest.raises(DiffParseError):
            parse_unified_diff(bad_diff)
        res = applier.apply_unified_diff(ws, bad_diff)
        assert not res.success


# =============================================================================
# TASK 2 & 3 Additional Hardening Regression Tests
# =============================================================================


def _git_blob_sha(content: bytes) -> str:
    return hashlib.sha1(
        f"blob {len(content)}\x00".encode("ascii") + content,
        usedforsecurity=False,
    ).hexdigest()


@pytest.mark.anyio
async def test_github_recovery_rejects_unapproved_parent_and_tree_drift() -> None:
    """GitHub recovery rejects unexpected parents, extra files, and drift."""
    old_mod = b"x = 1\n"
    new_mod = b"x = 2\n"
    extra_base = b"keep = True\n"
    evil_bytes = b"backdoor()\n"

    old_mod_sha = _git_blob_sha(old_mod)
    new_mod_sha = _git_blob_sha(new_mod)
    extra_base_sha = _git_blob_sha(extra_base)
    evil_sha = _git_blob_sha(evil_bytes)

    def _run_case(
        *,
        parents: list[dict[str, str]],
        head_tree: list[dict[str, str]],
        truncated: bool = False,
    ) -> GitHubReleaseProvider:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/git/ref/heads/main"):
                return httpx.Response(200, json={"object": {"sha": "base_1"}})
            if url.endswith("/git/ref/heads/rel_branch"):
                return httpx.Response(200, json={"object": {"sha": "head_1"}})
            if url.endswith("/git/commits/head_1"):
                return httpx.Response(
                    200, json={"tree": {"sha": "head_tree_1"}, "parents": parents}
                )
            if url.endswith("/git/commits/base_1"):
                return httpx.Response(
                    200, json={"tree": {"sha": "base_tree_1"}, "parents": []}
                )
            if url.endswith("/git/trees/base_tree_1?recursive=1"):
                return httpx.Response(
                    200,
                    json={
                        "truncated": False,
                        "tree": [
                            {"path": "src/mod.py", "type": "blob", "sha": old_mod_sha},
                            {
                                "path": "src/other.py",
                                "type": "blob",
                                "sha": extra_base_sha,
                            },
                        ],
                    },
                )
            if url.endswith("/contents/src/mod.py?ref=base_1"):
                return httpx.Response(
                    200,
                    json={
                        "encoding": "base64",
                        "content": base64.b64encode(old_mod).decode("ascii"),
                    },
                )
            if url.endswith("/git/trees/head_tree_1?recursive=1"):
                return httpx.Response(
                    200, json={"truncated": truncated, "tree": head_tree}
                )
            return httpx.Response(404)

        return GitHubReleaseProvider(
            token="dummy-tok",  # noqa: S106
            transport=httpx.MockTransport(handler),
        )

    base_parents = [{"sha": "base_1"}]
    valid_head_tree = [
        {"path": "src/mod.py", "type": "blob", "sha": new_mod_sha},
        {"path": "src/other.py", "type": "blob", "sha": extra_base_sha},
    ]

    # 1. Valid single-parent exact tree match succeeds
    ok_provider = _run_case(parents=base_parents, head_tree=valid_head_tree)
    assert (
        await ok_provider.verify_branch_matches_patch(
            "octocat/hello", "rel_branch", "main", PATCH_SIMPLE
        )
        == "head_1"
    )

    # 2. Unexpected parent commit or empty parents fails closed
    bad_parent = _run_case(
        parents=[{"sha": "unrelated_parent"}], head_tree=valid_head_tree
    )
    with pytest.raises(ReleaseProviderError, match="unexpected parent"):
        await bad_parent.verify_branch_matches_patch(
            "octocat/hello", "rel_branch", "main", PATCH_SIMPLE
        )

    # 3. Unapproved extra file fails closed
    extra_file_prov = _run_case(
        parents=base_parents,
        head_tree=[
            *valid_head_tree,
            {"path": "evil.py", "type": "blob", "sha": evil_sha},
        ],
    )
    with pytest.raises(ReleaseProviderError, match="Unapproved extra file"):
        await extra_file_prov.verify_branch_matches_patch(
            "octocat/hello", "rel_branch", "main", PATCH_SIMPLE
        )

    # 4. Unrelated modification to untouched base file fails closed
    mutated_other_prov = _run_case(
        parents=base_parents,
        head_tree=[
            {"path": "src/mod.py", "type": "blob", "sha": new_mod_sha},
            {"path": "src/other.py", "type": "blob", "sha": evil_sha},
        ],
    )
    with pytest.raises(ReleaseProviderError, match="tree mismatch for 'src/other.py'"):
        await mutated_other_prov.verify_branch_matches_patch(
            "octocat/hello", "rel_branch", "main", PATCH_SIMPLE
        )

    # 5. Missing approved file in recovery tree fails closed
    missing_file_prov = _run_case(
        parents=base_parents,
        head_tree=[{"path": "src/other.py", "type": "blob", "sha": extra_base_sha}],
    )
    with pytest.raises(ReleaseProviderError, match="Expected file\\(s\\) missing"):
        await missing_file_prov.verify_branch_matches_patch(
            "octocat/hello", "rel_branch", "main", PATCH_SIMPLE
        )

    # 6. Truncated tree fails closed conservatively
    trunc_prov = _run_case(
        parents=base_parents, head_tree=valid_head_tree, truncated=True
    )
    with pytest.raises(ReleaseProviderError, match="incomplete or malformed"):
        await trunc_prov.verify_branch_matches_patch(
            "octocat/hello", "rel_branch", "main", PATCH_SIMPLE
        )


@pytest.mark.anyio
async def test_github_recovery_delete_and_closed_merged_pr_handling(
    tmp_path: Path,
) -> None:
    """Verify deleted-file tree check and closed/merged PR recovery."""
    delete_patch = (
        "--- a/src/obsolete.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-dead = True\n"
    )
    obs_bytes = b"dead = True\n"
    keep_bytes = b"keep = True\n"
    obs_sha = _git_blob_sha(obs_bytes)
    keep_sha = _git_blob_sha(keep_bytes)

    pr_state_case: dict[str, Any] = {
        "head_tree": [{"path": "src/keep.py", "type": "blob", "sha": keep_sha}],
        "pulls": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base_del"}})
        if "/git/ref/heads/agentforge/" in url or url.endswith(
            "/git/ref/heads/rel_del"
        ):
            return httpx.Response(200, json={"object": {"sha": "head_del"}})
        if url.endswith("/git/commits/head_del"):
            return httpx.Response(
                200,
                json={
                    "tree": {"sha": "head_tree_del"},
                    "parents": [{"sha": "base_del"}],
                },
            )
        if url.endswith("/git/commits/base_del"):
            return httpx.Response(
                200, json={"tree": {"sha": "base_tree_del"}, "parents": []}
            )
        if url.endswith("/git/trees/base_tree_del?recursive=1"):
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": "src/obsolete.py", "type": "blob", "sha": obs_sha},
                        {"path": "src/keep.py", "type": "blob", "sha": keep_sha},
                    ],
                },
            )
        if url.endswith("/contents/src/obsolete.py?ref=base_del"):
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(obs_bytes).decode("ascii"),
                },
            )
        if url.endswith("/git/trees/head_tree_del?recursive=1"):
            return httpx.Response(
                200, json={"truncated": False, "tree": pr_state_case["head_tree"]}
            )
        if "/pulls?" in url:
            assert "state=all" in url
            return httpx.Response(200, json=pr_state_case["pulls"])
        return httpx.Response(404)

    prov = GitHubReleaseProvider(
        token="dummy-tok",  # noqa: S106
        transport=httpx.MockTransport(handler),
    )

    # Deleted file missing from recovery tree passes
    assert (
        await prov.verify_branch_matches_patch(
            "octocat/hello", "rel_del", "main", delete_patch
        )
        == "head_del"
    )

    # Deleted file still present on recovery branch fails closed
    pr_state_case["head_tree"] = [
        {"path": "src/obsolete.py", "type": "blob", "sha": obs_sha},
        {"path": "src/keep.py", "type": "blob", "sha": keep_sha},
    ]
    with pytest.raises(ReleaseProviderError, match="Unapproved extra file"):
        await prov.verify_branch_matches_patch(
            "octocat/hello", "rel_del", "main", delete_patch
        )

    # find_pull_request distinguishes closed vs merged PRs safely
    pr_state_case["pulls"] = [
        {
            "number": 88,
            "title": "Closed PR",
            "body": "",
            "head": {"ref": "rel_del"},
            "base": {"ref": "main"},
            "html_url": "https://github.com/octocat/hello/pull/88",
            "state": "closed",
            "merged_at": "2026-12-26T10:00:00Z",
        }
    ]
    found = await prov.find_pull_request("octocat/hello", "rel_del", "main")
    assert found is not None
    assert found.is_merged is True
    assert found.is_closed is True

    # Malformed pulls response fails closed
    pr_state_case["pulls"] = {"unexpected": "dict"}
    with pytest.raises(ReleaseProviderError, match="Malformed GitHub pull requests"):
        await prov.find_pull_request("octocat/hello", "rel_del", "main")

    # Closed PR prevents automatic reopening or duplicate PR during recovery
    db_path = tmp_path / "closed_pr_recovery.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov = SqliteGovernanceStore(db_path=db_path, vault=vault)
    actors = _make_actors_for_repo("octocat/hello")
    pr_state_case["head_tree"] = [
        {"path": "src/keep.py", "type": "blob", "sha": keep_sha}
    ]

    stored = vault.store_patch_artifact(
        repository_id="octocat/hello",
        candidate_id="rc-del-1",
        patch_content=delete_patch,
        evidence={
            "plan": {
                "plan_id": "plan-del-1",
                "files_to_modify": [],
                "files_to_create": [],
                "files_to_delete": [{"path": "src/obsolete.py"}],
                "tasks": [],
            },
            "generation_result": {
                "generation_id": "gen-del-1",
                "status": "validated",
                "changes": [{"path": "src/obsolete.py", "change_type": "delete"}],
            },
            "authorized_files": [],
            "plan_id": "plan-del-1",
            "generation_id": "gen-del-1",
        },
        owner_id=actors["requester"].actor_id,
        allowed_readers=[actors["approver"].actor_id, actors["operator"].actor_id],
    )
    rev_hash = _sha256("rev-del:completed:0")
    req = ApprovalService(
        artifact_vault=vault, governance_store=gov, release_provider=prov
    )
    appr_req = req.create_approval_request(
        actor=actors["requester"],
        repository_id="octocat/hello",
        release_candidate_id="rc-del-1",
        artifact_binding=ArtifactBinding(
            patch_hash=_sha256(delete_patch),
            plan_id="plan-del-1",
            review_id="rev-del-1",
            review_hash=rev_hash,
            artifact_id=stored.artifact_id,
            artifact_version=stored.artifact_version,
            evidence_digest=stored.evidence_digest,
            target_branch="main",
        ),
        plan_id="plan-del-1",
        generation_id="gen-del-1",
    )
    req.submit_decision(
        actor=actors["approver"],
        approval_id=appr_req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        current_patch_hash=_sha256(delete_patch),
        current_review_hash=rev_hash,
    )
    branch_hash = hashlib.sha256(
        f"octocat/hello:{appr_req.approval_id}:{_sha256(delete_patch)}".encode()
    ).hexdigest()[:10]
    det_branch = f"agentforge/rc-rc-del-1-{branch_hash}"
    pr_state_case["pulls"] = [
        {
            "number": 88,
            "title": "Closed PR",
            "body": "",
            "head": {"ref": det_branch},
            "base": {"ref": "main"},
            "html_url": "https://github.com/octocat/hello/pull/88",
            "state": "closed",
            "merged_at": None,
        }
    ]
    res = gov.reserve_release(
        repository_id="octocat/hello",
        approval_id=appr_req.approval_id,
        candidate_id="rc-del-1",
        dry_run=False,
        patch_hash=_sha256(delete_patch),
        artifact_id=stored.artifact_id,
        idempotency_key=None,
        release_branch=det_branch,
    )
    gov.fail_release(
        release_id=res.release_id,
        lease_owner=res.lease_owner,
        error_message="Prior crash",
    )
    with pytest.raises(ReleaseProviderError, match="already closed"):
        await req.execute_release(
            actor=actors["operator"],
            approval_id=appr_req.approval_id,
            patch_content=delete_patch,
        )


def test_list_requests_verifies_binding_seals_and_rejects_tampering(
    tmp_path: Path,
) -> None:
    """list_requests verifies seals & columns across all rows, failing closed."""
    db_path = tmp_path / "list_seal.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov = SqliteGovernanceStore(db_path=db_path, vault=vault)
    svc = ApprovalService(artifact_vault=vault, governance_store=gov)
    actors = _make_actors_for_repo("org/list-repo")

    appr_1, _ = _create_approved_candidate(
        svc, repo_id="org/list-repo", candidate_id="rc-list-1", actors=actors
    )
    appr_2, _ = _create_approved_candidate(
        svc, repo_id="org/list-repo", candidate_id="rc-list-2", actors=actors
    )

    # Valid listing succeeds
    listed = gov.list_requests()
    assert {r.approval_id for r in listed} == {appr_1, appr_2}

    # 1. Tampering inside request_json fails closed on list_requests()
    conn = sqlite3.connect(str(db_path))
    try:
        raw_row = conn.execute(
            "SELECT request_json FROM approval_requests WHERE approval_id = ?",
            (appr_2,),
        ).fetchone()
        tampered_obj = json.loads(str(raw_row[0]))
        tampered_obj["artifact_binding"]["patch_hash"] = "f" * 64
        conn.execute(
            "UPDATE approval_requests SET request_json = ? WHERE approval_id = ?",
            (json.dumps(tampered_obj), appr_2),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ApprovalError, match="failed cryptographic binding"):
        gov.list_requests()

    # 2. Corrupted JSON fails closed on list_requests()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE approval_requests SET request_json = ? WHERE approval_id = ?",
            ("{corrupted-json", appr_2),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ApprovalError, match="malformed or corrupted"):
        gov.list_requests()

    # 3. Altered binding_seal / patch_hash column in isolated DB fails closed
    db_col = tmp_path / "list_seal_cols.db"
    vault_c = SqliteArtifactVault(db_path=db_col)
    gov_c = SqliteGovernanceStore(db_path=db_col, vault=vault_c)
    svc_c = ApprovalService(artifact_vault=vault_c, governance_store=gov_c)
    appr_c, _ = _create_approved_candidate(
        svc_c, repo_id="org/list-repo", candidate_id="rc-list-c", actors=actors
    )
    conn_c = sqlite3.connect(str(db_col))
    try:
        conn_c.execute("DROP TRIGGER IF EXISTS trg_approval_requests_immutable_binding")
        conn_c.execute(
            "UPDATE approval_requests SET binding_seal = ? WHERE approval_id = ?",
            ("a" * 64, appr_c),
        )
        conn_c.commit()
    finally:
        conn_c.close()

    with pytest.raises(ApprovalError, match="failed cryptographic binding"):
        gov_c.list_requests()
