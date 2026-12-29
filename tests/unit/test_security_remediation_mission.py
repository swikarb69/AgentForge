"""Comprehensive regression and security tests for Master Security Remediation."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.api.routes.approval import approval_service
from backend.app.approval.artifact_vault import (
    ArtifactEvidence,
    ArtifactProvenance,
    ArtifactType,
    SqliteArtifactVault,
)
from backend.app.approval.exceptions import (
    ApprovalError,
    ArtifactMismatchError,
    ArtifactVaultError,
    ReleaseAuthorizationError,
    ReleaseConflictError,
    ReleaseNotReadyError,
    ReleaseProviderError,
    RepositoryPermissionError,
)
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.approval.identity import RepositoryPermission, UserIdentity
from backend.app.approval.integrity import compute_patch_sha256
from backend.app.approval.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalRole,
    ApprovalStatus,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.readiness import ReleaseReadinessEngine
from backend.app.approval.release_models import ReleaseStatus
from backend.app.approval.release_provider import (
    GitHubReleaseProvider,
    MockReleaseProvider,
)
from backend.app.approval.service import ApprovalService
from backend.app.core.config import settings
from backend.app.core.diff import DiffParseError, parse_unified_diff
from backend.app.core.paths import PathValidationError, validate_repo_relative_path
from backend.app.main import app


def _make_actors(repo_id: str = "org/repo") -> dict[str, UserIdentity]:
    return {
        "requester": UserIdentity(
            actor_id="dev_req",
            username="dev_req",
            display_name="Requester",
            roles=[ApprovalRole.REQUESTER],
            repository_permissions={repo_id: [RepositoryPermission.WRITE.value]},
        ),
        "approver": UserIdentity(
            actor_id="sec_approver",
            username="sec_approver",
            display_name="Approver",
            roles=[ApprovalRole.APPROVER],
            repository_permissions={repo_id: [RepositoryPermission.APPROVE.value]},
        ),
        "operator": UserIdentity(
            actor_id="rel_operator",
            username="rel_operator",
            display_name="Release Operator",
            roles=[ApprovalRole.RELEASE_OPERATOR],
            repository_permissions={repo_id: [RepositoryPermission.RELEASE.value]},
        ),
        "outsider": UserIdentity(
            actor_id="outsider_user",
            username="outsider_user",
            display_name="Outsider",
            roles=[ApprovalRole.REQUESTER],
            repository_permissions={"other/repo": [RepositoryPermission.READ.value]},
        ),
    }


def _sample_diff(path: str = "src/app.py", content: str = "print('ok')") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,1 +1,1 @@\n"
        "-print('old')\n"
        f"+{content}\n"
    )


def _create_vaulted_approved_request(
    service: ApprovalService,
    *,
    repo_id: str = "org/repo",
    candidate_id: str = "rc-sec-01",
    path: str = "src/app.py",
    patch_content: str | None = None,
    repaired: bool = False,
) -> tuple[ApprovalRequest, str, dict[str, UserIdentity]]:
    actors = _make_actors(repo_id)
    patch = patch_content if patch_content is not None else _sample_diff(path=path)
    patch_hash = compute_patch_sha256(patch)
    plan_payload = {
        "plan_id": "plan-sec-01",
        "files_to_modify": [{"path": path}],
        "files_to_create": [],
        "tasks": [],
    }
    gen_payload = {
        "generation_id": "gen-sec-01",
        "status": "validated",
        "changes": [{"path": path, "change_type": "modify"}],
    }
    rep_payload = (
        {
            "repair_id": "rep-sec-01",
            "changes": [{"path": path, "change_type": "modify"}],
            "patch_content": patch,
        }
        if repaired
        else None
    )
    stored = service.artifact_vault.store_patch_artifact(
        repository_id=repo_id,
        candidate_id=candidate_id,
        patch_content=patch,
        artifact_type=(
            ArtifactType.REPAIRED_PATCH if repaired else ArtifactType.GENERATED_PATCH
        ),
        evidence=ArtifactEvidence(
            plan=plan_payload,
            generation_result=gen_payload,
            repair_result=rep_payload,
            authorized_files=[path],
            plan_id="plan-sec-01",
            generation_id="gen-sec-01",
            repair_id="rep-sec-01" if repaired else None,
        ),
        owner_id=actors["requester"].actor_id,
        allowed_readers=[actors["approver"].actor_id, actors["operator"].actor_id],
    )
    binding = ArtifactBinding(
        patch_hash=patch_hash,
        plan_id="plan-sec-01",
        review_id="rev-sec-01",
        review_hash="b" * 64,
        artifact_id=stored.artifact_id,
        artifact_version=stored.artifact_version,
        evidence_digest=stored.evidence_digest,
        target_branch="main",
    )
    req = service.create_approval_request(
        actor=actors["requester"],
        repository_id=repo_id,
        release_candidate_id=candidate_id,
        artifact_binding=binding,
        plan_id="plan-sec-01",
        generation_id="gen-sec-01",
        repair_id="rep-sec-01" if repaired else None,
        review_id="rev-sec-01",
    )
    service.submit_decision(
        actor=actors["approver"],
        approval_id=req.approval_id,
        outcome=DecisionOutcome.APPROVED,
        comments="Verified exact patch hash",
        current_patch_hash=patch_hash,
        current_review_hash="b" * 64,
        associated_artifact_id=stored.artifact_id,
        associated_artifact_version=stored.artifact_version,
    )
    return service.get_approval_request(req.approval_id), patch, actors


# ==============================================================================
# Part 2 & 3: Path Normalization, Diff Parser, Integrity & Check 13 Tests
# ==============================================================================


@pytest.mark.parametrize(
    "unsafe_path",
    [
        ".env",
        "config/.env.production",
        "certs/server.pem",
        "../../escape.py",
        "src/../../secret.py",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
        "D:relative_drive.py",
        "\\\\attacker\\share\\payload.py",
        "//attacker/share/payload.py",
        "src/evil\x00.py",
        "src\\app.py",
        "src/%2e%2e/secret.py",
        "src/./app.py",
        "src//app.py",
        "src/file.py:stream",
    ],
)
def test_canonical_path_validator_rejects_all_unsafe_forms(unsafe_path: str) -> None:
    """Shared path validator must reject all traversal, encoding, and UNC attacks."""
    with pytest.raises(PathValidationError):
        validate_repo_relative_path(unsafe_path)


def test_patch_integrity_newline_and_unicode_sensitivity() -> None:
    """Exact UTF-8 bytes including CRLF/LF and Unicode are preserved and verified."""
    unicode_patch = _sample_diff(content="# café — λ-check 🚀")
    crlf_patch = unicode_patch.replace("\n", "\r\n")

    svc = ApprovalService()
    req, _, actors = _create_vaulted_approved_request(svc, patch_content=unicode_patch)

    with pytest.raises(ArtifactMismatchError, match="SHA-256 mismatch"):
        anyio.run(
            svc.execute_release,
            actors["operator"],
            req.approval_id,
            False,
            crlf_patch,
        )


def test_diff_parser_handles_adds_renames_deletes_and_rejects_binary_malformed() -> (
    None
):
    """Strict unified diff parser supports multi-file adds/renames and rejects abuse."""
    multi_diff = (
        "diff --git a/src/new_mod.py b/src/new_mod.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/src/new_mod.py\n"
        "@@ -0,0 +1,1 @@\n"
        "+x = 1\n"
        "diff --git a/src/old_name.py b/src/new_name.py\n"
        "rename from src/old_name.py\n"
        "rename to src/new_name.py\n"
        "--- a/src/old_name.py\n"
        "+++ b/src/new_name.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-v = 1\n"
        "+v = 2\n"
    )
    parsed = parse_unified_diff(multi_diff)
    assert set(parsed.paths) == {"src/new_mod.py", "src/old_name.py", "src/new_name.py"}

    binary_diff = (
        "diff --git a/src/bin.dat b/src/bin.dat\n"
        "GIT binary patch\n"
        "literal 4\n"
        "LcmZQzU|<0R002M$\n"
    )
    with pytest.raises(DiffParseError, match="Binary patches are prohibited"):
        parse_unified_diff(binary_diff)

    malformed_hunk = "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,3 +1,1 @@\n-a\n+b\n"
    with pytest.raises(DiffParseError, match="Incomplete hunk"):
        parse_unified_diff(malformed_hunk)


def test_check13_blocks_metadata_spoofing_and_stale_evidence() -> None:
    """Check 13 fails closed on spoofed metadata, missing plan, deletes, stale gen."""
    engine = ReleaseReadinessEngine()
    patch = _sample_diff()
    patch_hash = compute_patch_sha256(patch)
    actors = _make_actors()
    req = ApprovalRequest(
        approval_id="appr-c13-1",
        repository_id="org/repo",
        release_candidate_id="rc-c13-1",
        requested_by=actors["requester"].actor_id,
        artifact_binding=ArtifactBinding(patch_hash=patch_hash, plan_id="plan-1"),
        status=ApprovalStatus.APPROVED,
        decisions=[
            ApprovalDecision(
                decision_id="d1",
                approval_id="appr-c13-1",
                actor_id=actors["approver"].actor_id,
                actor_role=ApprovalRole.APPROVER,
                outcome=DecisionOutcome.APPROVED,
                associated_patch_hash=patch_hash,
            )
        ],
        # Attempt caller-controlled metadata spoofing
        metadata={
            "generation_result": {
                "changes": [{"path": "src/app.py", "change_type": "modify"}]
            }
        },
    )

    # 1. Spoofed metadata alone fails (no trusted generation_result & no plan)
    rep_meta = engine.evaluate(request=req, patch_content=patch)
    assert rep_meta.is_release_ready is False
    assert "unauthorized_changes_check" in rep_meta.failed_checks

    # 2. Missing plan fails even when generation_result is supplied
    rep_no_plan = engine.evaluate(
        request=req,
        generation_result={"changes": [{"path": "src/app.py"}]},
        patch_content=patch,
    )
    assert rep_no_plan.is_release_ready is False
    assert any(
        "Missing trusted implementation plan" in b for b in rep_no_plan.blocking_reasons
    )

    # 3. Deletion diff rejected when not authorized by plan
    del_patch = (
        "diff --git a/src/app.py b/src/app.py\n"
        "deleted file mode 100644\n"
        "--- a/src/app.py\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-print('bye')\n"
    )
    del_hash = compute_patch_sha256(del_patch)
    req_del = req.model_copy(
        update={
            "artifact_binding": ArtifactBinding(patch_hash=del_hash, plan_id="plan-1"),
            "decisions": [
                ApprovalDecision(
                    decision_id="d-del",
                    approval_id="appr-c13-1",
                    actor_id=actors["approver"].actor_id,
                    actor_role=ApprovalRole.APPROVER,
                    outcome=DecisionOutcome.APPROVED,
                    associated_patch_hash=del_hash,
                )
            ],
            "binding_seal": None,
        }
    )
    req_del.binding_seal = req_del.artifact_binding.compute_binding_seal()
    rep_del = engine.evaluate(
        request=req_del,
        plan={"plan_id": "plan-1", "files_to_modify": [{"path": "src/app.py"}]},
        generation_result={
            "changes": [{"path": "src/app.py", "change_type": "delete"}]
        },
        patch_content=del_patch,
    )
    assert rep_del.is_release_ready is False
    assert any("Unauthorized file deletion" in b for b in rep_del.blocking_reasons)

    # 4. Stale generation evidence (gen had different patch_content)
    repaired_patch = _sample_diff(content="print('repaired')")
    repaired_hash = compute_patch_sha256(repaired_patch)
    req_rep = ApprovalRequest(
        approval_id="appr-c13-rep",
        repository_id="org/repo",
        release_candidate_id="rc-c13-rep",
        requested_by=actors["requester"].actor_id,
        artifact_binding=ArtifactBinding(patch_hash=repaired_hash, plan_id="plan-1"),
        status=ApprovalStatus.APPROVED,
        decisions=[
            ApprovalDecision(
                decision_id="d-rep",
                approval_id="appr-c13-rep",
                actor_id=actors["approver"].actor_id,
                actor_role=ApprovalRole.APPROVER,
                outcome=DecisionOutcome.APPROVED,
                associated_patch_hash=repaired_hash,
            )
        ],
    )
    rep_stale = engine.evaluate(
        request=req_rep,
        plan={"plan_id": "plan-1", "files_to_modify": [{"path": "src/app.py"}]},
        generation_result={
            "changes": [{"path": "src/app.py"}],
            "patch_content": patch,  # original stale patch!
        },
        patch_content=repaired_patch,
    )
    assert rep_stale.is_release_ready is False
    assert any("Stale generation evidence" in b for b in rep_stale.blocking_reasons)


# ==============================================================================
# Part 4 & 5: Cryptographic Approval Binding & Durable Artifact Vault Tests
# ==============================================================================


@pytest.mark.anyio
async def test_post_approval_binding_mutation_is_detected_and_blocked(
    tmp_path: Path,
) -> None:
    """Mutating bound patch_hash fails seal & blocks release under RAM/SQLite."""
    from backend.app.approval.request_service import ApprovalRequestService

    svc = ApprovalService()
    req, _, actors = _create_vaulted_approved_request(svc)

    evil_patch = _sample_diff(content="print('backdoor')")
    req.artifact_binding.patch_hash = compute_patch_sha256(evil_patch)

    # 1. Direct readiness engine rejects mutated binding_seal
    engine_report = svc.readiness_engine.evaluate(request=req, patch_content=evil_patch)
    assert engine_report.is_release_ready is False
    assert "artifact_hash_match" in engine_report.failed_checks

    # 2. Authoritative SQLite store ignores RAM mutation and blocks evil patch
    service_report = svc.evaluate_readiness(req.approval_id, patch_content=evil_patch)
    assert service_report.is_release_ready is False
    with pytest.raises((ArtifactMismatchError, ApprovalError, ReleaseNotReadyError)):
        await svc.execute_release(
            actor=actors["operator"],
            approval_id=req.approval_id,
            patch_content=evil_patch,
        )

    # 3. Direct in-memory-only service (governance_store=None) rejects mutated seal
    mem_reqs = ApprovalRequestService(governance_store=None)
    mem_req = mem_reqs.create_request(
        actor=actors["requester"],
        repository_id="org/repo",
        release_candidate_id="rc-mem",
        artifact_binding=ArtifactBinding(
            patch_hash=compute_patch_sha256(_sample_diff()),
            target_branch="main",
        ),
    )
    mem_req.artifact_binding.patch_hash = compute_patch_sha256(evil_patch)
    with pytest.raises(ArtifactMismatchError, match="binding integrity seal"):
        mem_reqs.get_request(mem_req.approval_id)

    # 4. Direct SQLite tampering of stored request_json fails seal verification
    db_file = tmp_path / "tampered_gov.db"
    tampered_svc = ApprovalService(
        artifact_vault=SqliteArtifactVault(db_path=tmp_path / "tampered_vault.db"),
        governance_store=SqliteGovernanceStore(db_path=db_file),
    )
    db_req, _, _ = _create_vaulted_approved_request(tampered_svc)
    tampered_payload = db_req.model_copy(
        update={
            "artifact_binding": ArtifactBinding(
                patch_hash=compute_patch_sha256(evil_patch),
                target_branch="main",
            )
        }
    ).model_dump_json()
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE approval_requests SET request_json = ? WHERE approval_id = ?",
            (tampered_payload, db_req.approval_id),
        )
        conn.commit()
    with pytest.raises(ApprovalError, match="binding integrity verification"):
        tampered_svc.evaluate_readiness(db_req.approval_id, patch_content=evil_patch)


def test_artifact_vault_immutability_corruption_isolation_and_restart(
    tmp_path: Path,
) -> None:
    """Verify disk persistence, immutability, isolation, and tamper detection."""
    db_file = tmp_path / "vault.db"
    vault1 = SqliteArtifactVault(db_path=db_file)
    patch = _sample_diff()
    actors = _make_actors("org/repo-a")

    stored = vault1.store_patch_artifact(
        repository_id="org/repo-a",
        candidate_id="rc-persist-1",
        patch_content=patch,
        evidence=ArtifactEvidence(
            plan={"plan_id": "p1", "files_to_modify": [{"path": "src/app.py"}]},
            generation_result={"changes": [{"path": "src/app.py"}]},
            authorized_files=["src/app.py"],
            plan_id="p1",
            generation_id="g1",
        ),
        provenance=ArtifactProvenance(
            source_stage="code_generation", created_by="dev_req"
        ),
        owner_id="dev_req",
        allowed_readers=["sec_approver"],
        artifact_version=1,
    )

    # 1. Cross-repository isolation blocks reading from another repo
    with pytest.raises(ArtifactVaultError, match="cross-repository"):
        vault1.get_artifact(repository_id="org/repo-b", artifact_id=stored.artifact_id)

    # 2. Unauthorized actor retrieval rejected
    with pytest.raises(RepositoryPermissionError):
        vault1.get_artifact(
            repository_id="org/repo-a",
            artifact_id=stored.artifact_id,
            actor=actors["outsider"],
        )

    # 3. Overwriting same (repo, candidate, version) with different content rejected
    with pytest.raises(ArtifactVaultError, match="Immutable artifact conflict"):
        vault1.store_patch_artifact(
            repository_id="org/repo-a",
            candidate_id="rc-persist-1",
            patch_content=_sample_diff(content="print('different')"),
            artifact_version=1,
        )

    # 4. Restart persistence: brand-new vault instance retrieves identical bytes
    vault2 = SqliteArtifactVault(db_path=db_file)
    reloaded = vault2.get_artifact(
        repository_id="org/repo-a",
        artifact_id=stored.artifact_id,
        expected_patch_hash=stored.patch_sha256,
        actor=actors["approver"],
    )
    assert reloaded.patch_bytes == stored.patch_bytes
    assert reloaded.evidence_digest == stored.evidence_digest

    # 5. SQL-level immutability triggers block UPDATE/DELETE on artifact_vault
    raw_conn = sqlite3.connect(str(db_file))
    try:
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            raw_conn.execute(
                "UPDATE artifact_vault SET patch_bytes = ? WHERE artifact_id = ?",
                (b"tampered", stored.artifact_id),
            )
    finally:
        raw_conn.close()


# ==============================================================================
# Part 6 & 7: Idempotency, Dry-Run Isolation, Concurrency & Replay Tests
# ==============================================================================


@pytest.mark.anyio
async def test_dry_run_does_not_poison_live_release_and_repo_isolation() -> None:
    """Dry run never blocks live release; identical candidates across repos isolate."""
    svc = ApprovalService()
    req_a, patch_a, actors_a = _create_vaulted_approved_request(
        svc, repo_id="org/repo-a", candidate_id="rc-shared"
    )
    req_b, patch_b, actors_b = _create_vaulted_approved_request(
        svc, repo_id="org/repo-b", candidate_id="rc-shared"
    )

    # 1. Dry run with idempotency key succeeds cleanly
    dry_rec = await svc.execute_release(
        actor=actors_a["operator"],
        approval_id=req_a.approval_id,
        dry_run=True,
        idempotency_key="ship-1",
    )
    assert dry_rec.dry_run is True

    # 2. Live release with SAME idempotency key runs real provider
    live_a = await svc.execute_release(
        actor=actors_a["operator"],
        approval_id=req_a.approval_id,
        dry_run=False,
        idempotency_key="ship-1",
    )
    assert live_a.dry_run is False
    assert live_a.release_id != dry_rec.release_id

    # 3. Same candidate_id + idempotency_key on DIFFERENT repository runs separately
    live_b = await svc.execute_release(
        actor=actors_b["operator"],
        approval_id=req_b.approval_id,
        dry_run=False,
        idempotency_key="ship-1",
    )
    assert live_b.repository_id == "org/repo-b"
    assert live_b.release_id != live_a.release_id

    # 4. Reusing idempotency_key in same repo for different patch/approval conflicts
    req_a2, _, _ = _create_vaulted_approved_request(
        svc,
        repo_id="org/repo-a",
        candidate_id="rc-other",
        patch_content=_sample_diff(content="print('v2')"),
    )
    with pytest.raises(ReleaseConflictError):
        await svc.execute_release(
            actor=actors_a["operator"],
            approval_id=req_a2.approval_id,
            dry_run=False,
            idempotency_key="ship-1",
        )


@pytest.mark.anyio
async def test_concurrent_duplicate_releases_execute_provider_once() -> None:
    """Simultaneous release calls must never duplicate branches, commits, or PRs."""

    class SlowMockProvider(MockReleaseProvider):
        async def create_branch(
            self, repository_id: str, base_branch: str, new_branch: str
        ) -> str:
            await anyio.sleep(0.05)
            return await super().create_branch(repository_id, base_branch, new_branch)

    provider = SlowMockProvider()
    svc = ApprovalService(release_provider=provider)
    req, _, actors = _create_vaulted_approved_request(svc, candidate_id="rc-concurrent")

    outcomes: list[object] = []

    async def _worker() -> None:
        try:
            rec = await svc.execute_release(
                actor=actors["operator"],
                approval_id=req.approval_id,
                dry_run=False,
            )
            outcomes.append(rec)
        except ReleaseConflictError as exc:
            outcomes.append(exc)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_worker)
        tg.start_soon(_worker)

    succeeded = [o for o in outcomes if not isinstance(o, ReleaseConflictError)]
    conflicts = [o for o in outcomes if isinstance(o, ReleaseConflictError)]
    assert len(succeeded) == 1
    assert len(conflicts) == 1
    assert len(provider.commits.get("org/repo", [])) == 1
    assert len(provider.pull_requests.get("org/repo", {})) == 1


@pytest.mark.anyio
async def test_replay_after_revocation_is_rejected_and_stale_lease_recovers(
    tmp_path: Path,
) -> None:
    """Revoked approvals block replay; stale IN_PROGRESS leases recover cleanly."""
    db_path = tmp_path / "governance.db"
    vault = SqliteArtifactVault(db_path=db_path)
    gov_store = SqliteGovernanceStore(vault=vault, lease_ttl_seconds=0.05)
    svc = ApprovalService(artifact_vault=vault, governance_store=gov_store)
    req, patch, actors = _create_vaulted_approved_request(svc, candidate_id="rc-replay")

    rec1 = await svc.execute_release(
        actor=actors["operator"], approval_id=req.approval_id
    )
    assert rec1.status == ReleaseStatus.SUCCEEDED

    # Revoke approval -> repeated release must fail closed, not return cached record
    svc.revoke_approval(
        actors["approver"], req.approval_id, "Post-release security hold"
    )
    with pytest.raises((ReleaseNotReadyError, ReleaseAuthorizationError)):
        await svc.execute_release(actor=actors["operator"], approval_id=req.approval_id)

    # Stale IN_PROGRESS lease recovery on disk DB across restart
    req2, patch2, actors2 = _create_vaulted_approved_request(
        svc, candidate_id="rc-stale"
    )
    stale_res = gov_store.reserve_release(
        repository_id="org/repo",
        approval_id=req2.approval_id,
        candidate_id="rc-stale",
        dry_run=False,
        patch_hash=req2.artifact_binding.patch_hash,
        artifact_id=req2.artifact_binding.artifact_id,
        idempotency_key="stale-k",
        lease_ttl_seconds=0.01,
    )
    assert stale_res.release_id
    await anyio.sleep(0.05)

    # Fresh service instance after restart reclaims expired lease and succeeds
    vault_restarted = SqliteArtifactVault(db_path=db_path)
    gov_restarted = SqliteGovernanceStore(vault=vault_restarted)
    svc_restarted = ApprovalService(
        artifact_vault=vault_restarted, governance_store=gov_restarted
    )
    recovered = await svc_restarted.execute_release(
        actor=actors2["operator"],
        approval_id=req2.approval_id,
        idempotency_key="stale-k",
    )
    assert recovered.status == ReleaseStatus.SUCCEEDED


# ==============================================================================
# Part 8: Real GitHub Provider Git Data API & Failure-Mode Tests
# ==============================================================================


@pytest.mark.anyio
async def test_github_provider_git_data_pipeline_retries_and_tree_verification() -> (
    None
):
    """Verify blob/tree/verify/commit/ref pipeline, 429 retry, and auth fail-closed."""
    dummy_gh_tok = "-".join(("fake", "test", "only"))
    patch = _sample_diff(path="src/app.py", content="print('real_gh')")
    orig_b64 = base64.b64encode(b"print('old')\n").decode("ascii")
    expected_new_b64 = base64.b64encode(b"print('real_gh')\n").decode("ascii")

    calls: list[tuple[str, str]] = []
    flaky_tree_attempts = {"count": 0}
    seen_blob_payloads: list[dict[str, object]] = []
    seen_ref_patch: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if request.method == "GET" and path.endswith("/git/ref/heads/rc-branch"):
            return httpx.Response(200, json={"object": {"sha": "a" * 40}})
        if request.method == "GET" and path.endswith(f"/git/commits/{'a' * 40}"):
            return httpx.Response(200, json={"tree": {"sha": "b" * 40}})
        if request.method == "GET" and path.endswith("/contents/src/app.py"):
            return httpx.Response(200, json={"encoding": "base64", "content": orig_b64})
        if request.method == "POST" and path.endswith("/git/blobs"):
            seen_blob_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"sha": "c" * 40})
        if request.method == "POST" and path.endswith("/git/trees"):
            flaky_tree_attempts["count"] += 1
            if flaky_tree_attempts["count"] == 1:
                return httpx.Response(429, json={"message": "rate limit"})
            return httpx.Response(201, json={"sha": "d" * 40})
        if request.method == "GET" and path.endswith(f"/git/trees/{'d' * 40}"):
            return httpx.Response(
                200,
                json={
                    "tree": [{"path": "src/app.py", "type": "blob", "sha": "c" * 40}]
                },
            )
        if request.method == "POST" and path.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "e" * 40})
        if request.method == "PATCH" and path.endswith("/git/refs/heads/rc-branch"):
            seen_ref_patch.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"object": {"sha": "e" * 40}})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    provider = GitHubReleaseProvider(
        token=dummy_gh_tok,
        max_retries=2,
        retry_backoff_seconds=0.01,
        transport=transport,
    )
    commit_sha = await provider.commit_changes(
        repository_id="org/repo",
        branch="rc-branch",
        patch_content=patch,
        commit_message="Release real commit",
        author_name="AgentForge",
        author_email="release@agentforge.internal",
    )
    assert commit_sha == "e" * 40
    assert seen_blob_payloads[0]["content"] == expected_new_b64
    assert seen_ref_patch[0]["force"] is False
    assert flaky_tree_attempts["count"] == 2
    assert not any(path.endswith("/merge") for _, path in calls)

    # Unauthorized GitHub token (401) must fail closed immediately without token leak
    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": f"Bad credentials {dummy_gh_tok}"})

    bad_provider = GitHubReleaseProvider(
        token=dummy_gh_tok,
        transport=httpx.MockTransport(auth_fail_handler),
    )
    with pytest.raises(ReleaseProviderError) as exc_info:
        await bad_provider.create_branch("org/repo", "main", "rc-new")
    assert dummy_gh_tok not in str(exc_info.value)

    # Branch conflict (422 Reference already exists) must fail cleanly
    def conflict_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"object": {"sha": "a" * 40}})
        return httpx.Response(422, json={"message": "Reference already exists"})

    conflict_provider = GitHubReleaseProvider(
        token=dummy_gh_tok,
        transport=httpx.MockTransport(conflict_handler),
    )
    with pytest.raises(ReleaseProviderError, match="422"):
        await conflict_provider.create_branch("org/repo", "main", "existing-branch")

    # Tree verification mismatch must abort commit creation cleanly
    def tree_mismatch_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if request.method == "GET" and p.endswith("/git/ref/heads/rc-branch"):
            return httpx.Response(200, json={"object": {"sha": "a" * 40}})
        if request.method == "GET" and "/git/commits/" in p:
            return httpx.Response(200, json={"tree": {"sha": "b" * 40}})
        if request.method == "GET" and "/contents/" in p:
            return httpx.Response(200, json={"encoding": "base64", "content": orig_b64})
        if request.method == "POST" and p.endswith("/git/blobs"):
            return httpx.Response(201, json={"sha": "c" * 40})
        if request.method == "POST" and p.endswith("/git/trees"):
            return httpx.Response(201, json={"sha": "d" * 40})
        if request.method == "GET" and p.endswith(f"/git/trees/{'d' * 40}"):
            return httpx.Response(
                200,
                json={
                    "tree": [{"path": "src/app.py", "type": "blob", "sha": "9" * 40}]
                },
            )
        return httpx.Response(500)

    mismatch_provider = GitHubReleaseProvider(
        token=dummy_gh_tok,
        transport=httpx.MockTransport(tree_mismatch_handler),
    )
    with pytest.raises(ReleaseProviderError, match="verification failed"):
        await mismatch_provider.commit_changes(
            "org/repo", "rc-branch", patch, "msg", "Op", "op@example.com"
        )


def test_production_refuses_mock_release_provider_fallback(tmp_path: Path) -> None:
    """In production with no GITHUB_TOKEN, ApprovalService must never use mock."""
    with (
        patch.object(settings, "ENVIRONMENT", "production"),
        patch.object(settings, "GITHUB_TOKEN", None),
        patch.object(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'prod.db'}"),
    ):
        svc = ApprovalService()
        assert isinstance(svc.release_provider, GitHubReleaseProvider)
        with pytest.raises(ReleaseProviderError, match="requires a valid GITHUB_TOKEN"):
            svc.release_provider._ensure_token()


def test_api_release_rejects_idempotency_hash_conflict_with_409() -> None:
    """HTTP API returns 409 Conflict when an idempotency key is reused across hashes."""
    client = TestClient(app)
    patch1 = _sample_diff(content="print('v1')")
    stored = approval_service.artifact_vault.store_patch_artifact(
        repository_id="swikarb69/AgentForge",
        candidate_id="RC-409-1",
        patch_content=patch1,
        evidence={
            "plan": {"plan_id": "p409", "files_to_modify": [{"path": "src/app.py"}]},
            "generation_result": {"changes": [{"path": "src/app.py"}]},
            "authorized_files": ["src/app.py"],
            "plan_id": "p409",
        },
        owner_id="agent_coder",
        allowed_readers=["lead_approver", "release_engineer"],
    )
    r1 = client.post(
        "/api/v1/approval/requests",
        json={
            "repository_id": "swikarb69/AgentForge",
            "release_candidate_id": "RC-409-1",
            "artifact_binding": {
                "patch_hash": stored.patch_sha256,
                "plan_id": "p409",
                "review_id": "rev-409",
                "review_hash": "b" * 64,
                "artifact_id": stored.artifact_id,
                "artifact_version": stored.artifact_version,
                "evidence_digest": stored.evidence_digest,
                "target_branch": "main",
            },
            "actor_token": "agent_coder",
        },
    )
    assert r1.status_code == 201
    appr_id1 = r1.json()["approval_id"]
    client.post(
        f"/api/v1/approval/requests/{appr_id1}/decide",
        json={
            "actor_token": "lead_approver",
            "outcome": DecisionOutcome.APPROVED.value,
            "current_patch_hash": stored.patch_sha256,
        },
    )
    ok_rel = client.post(
        f"/api/v1/approval/requests/{appr_id1}/release",
        json={"actor_token": "release_engineer", "idempotency_key": "api-k-409"},
    )
    assert ok_rel.status_code == 201

    patch2 = _sample_diff(content="print('v2')")
    stored2 = approval_service.artifact_vault.store_patch_artifact(
        repository_id="swikarb69/AgentForge",
        candidate_id="RC-409-2",
        patch_content=patch2,
        evidence={
            "plan": {"plan_id": "p409b", "files_to_modify": [{"path": "src/app.py"}]},
            "generation_result": {"changes": [{"path": "src/app.py"}]},
            "authorized_files": ["src/app.py"],
            "plan_id": "p409b",
        },
        owner_id="agent_coder",
        allowed_readers=["lead_approver", "release_engineer"],
    )
    r2 = client.post(
        "/api/v1/approval/requests",
        json={
            "repository_id": "swikarb69/AgentForge",
            "release_candidate_id": "RC-409-2",
            "artifact_binding": {
                "patch_hash": stored2.patch_sha256,
                "plan_id": "p409b",
                "review_id": "rev-409b",
                "review_hash": "b" * 64,
                "artifact_id": stored2.artifact_id,
                "artifact_version": stored2.artifact_version,
                "evidence_digest": stored2.evidence_digest,
                "target_branch": "main",
            },
            "actor_token": "agent_coder",
        },
    )
    appr_id2 = r2.json()["approval_id"]
    client.post(
        f"/api/v1/approval/requests/{appr_id2}/decide",
        json={
            "actor_token": "lead_approver",
            "outcome": DecisionOutcome.APPROVED.value,
            "current_patch_hash": stored2.patch_sha256,
        },
    )
    conflict_rel = client.post(
        f"/api/v1/approval/requests/{appr_id2}/release",
        json={"actor_token": "release_engineer", "idempotency_key": "api-k-409"},
    )
    assert conflict_rel.status_code == 409
