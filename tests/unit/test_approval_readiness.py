"""Unit tests for release readiness validation engine."""

from typing import Any

from backend.app.approval.integrity import compute_patch_sha256
from backend.app.approval.models import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalRiskLevel,
    ApprovalRole,
    ApprovalStatus,
    ArtifactBinding,
    DecisionOutcome,
)
from backend.app.approval.readiness import (
    ReadinessStatus,
    ReleaseReadinessEngine,
)

VALID_PATCH_CONTENT = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,1 +1,1 @@\n"
    "-print('old')\n"
    "+print('ready')\n"
)
VALID_HASH_A = compute_patch_sha256(VALID_PATCH_CONTENT)
VALID_HASH_B = "b" * 64
VALID_HASH_C = "c" * 64


def make_approved_candidate() -> ApprovalRequest:
    """Helper creating a fully approved, valid candidate request."""
    policy = ApprovalPolicy(minimum_approvers=1, required_roles=[ApprovalRole.APPROVER])
    binding = ArtifactBinding(
        patch_hash=VALID_HASH_A,
        plan_id="plan_01",
        plan_hash=VALID_HASH_C,
        review_id="rev_01",
        review_hash=VALID_HASH_B,
        target_branch="main",
    )
    decision = ApprovalDecision(
        decision_id="dec_01",
        approval_id="appr_ready_01",
        actor_id="lead_eng",
        actor_role=ApprovalRole.APPROVER,
        outcome=DecisionOutcome.APPROVED,
        associated_patch_hash=VALID_HASH_A,
        associated_review_hash=VALID_HASH_B,
    )
    return ApprovalRequest(
        approval_id="appr_ready_01",
        repository_id="repo_corp",
        release_candidate_id="rc_100",
        requested_by="bot_coder",
        approval_policy=policy,
        artifact_binding=binding,
        status=ApprovalStatus.APPROVED,
        risk_level=ApprovalRiskLevel.LOW,
        decisions=[decision],
        metadata={
            "generation_result": {
                "changes": [{"path": "src/app.py", "content": "print('ready')\n"}]
            }
        },
    )


class MockReviewSummary:
    critical_count = 0
    high_count = 0


class MockReviewReport:
    summary = MockReviewSummary()
    blockers: list[str] = []


class MockVerificationReport:
    verification_passed = True
    failures: list[str] = []


class MockPlan:
    plan_id = "plan_01"
    files_to_modify = [type("FileChange", (), {"path": "src/app.py"})()]
    files_to_create: list[Any] = []
    tasks: list[Any] = []


# ==============================================================================
# Release Readiness Engine Tests
# ==============================================================================


def test_readiness_all_checks_passed() -> None:
    """Test fully compliant candidate produces READY verdict."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        generation_result=req.metadata["generation_result"],
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is True
    assert report.status == ReadinessStatus.READY
    assert len(report.failed_checks) == 0
    assert len(report.blocking_reasons) == 0
    assert report.obtained_approvals == 1
    assert "repository_reference" in report.passed_checks
    assert "critical_findings_check" in report.passed_checks


def test_readiness_fails_on_missing_review_report() -> None:
    """Test candidate blocked when mandatory review report is missing."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()
    req.artifact_binding.review_id = None

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=None,
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert report.status in (ReadinessStatus.BLOCKED, ReadinessStatus.REQUIRES_REVIEW)
    assert "review_report_presence" in report.failed_checks


def test_readiness_fails_on_critical_review_findings() -> None:
    """Test candidate blocked when review contains critical findings."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    class BadReviewSummary:
        critical_count = 2

    class BadReviewReport:
        summary = BadReviewSummary()
        blockers = ["Critical security alert: command injection"]

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=BadReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert report.status == ReadinessStatus.BLOCKED
    assert "critical_findings_check" in report.failed_checks


def test_readiness_fails_on_unapproved_status() -> None:
    """Test candidate not ready when status is PENDING or REJECTED."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()
    req.status = ApprovalStatus.PENDING

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert report.status == ReadinessStatus.NOT_READY
    assert "approval_status_valid" in report.failed_checks


def test_readiness_fails_on_execution_verification_failure() -> None:
    """Test candidate fails when sandbox execution did not pass."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    class FailingVerification:
        verification_passed = False
        failures = ["test_auth_flow failed with AssertionError"]

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=FailingVerification(),
        review_report=MockReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "execution_verification" in report.failed_checks
    assert any("Execution verification failed" in b for b in report.blocking_reasons)


def test_readiness_fails_on_unresolved_repair_session() -> None:
    """Test candidate fails when an automatic repair session was left unresolved."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    class FailedRepair:
        status = "failed"

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        repair_session=FailedRepair(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "repair_status" in report.failed_checks


def test_readiness_fails_on_artifact_hash_mismatch() -> None:
    """Test candidate fails when current patch hash differs from bound hash."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        current_patch_hash="9" * 64,  # altered
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "artifact_hash_match" in report.failed_checks


def test_readiness_fails_on_disallowed_target_branch() -> None:
    """Test candidate fails when target branch violates policy."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()
    req.artifact_binding.target_branch = "unauthorized_feature_branch"

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "target_branch_valid" in report.failed_checks


def test_readiness_fails_on_plan_id_mismatch() -> None:
    """Test candidate fails when upstream plan ID does not match bound plan ID."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    class MismatchedPlan:
        plan_id = "completely_different_plan"

    report = engine.evaluate(
        request=req,
        plan=MismatchedPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "plan_verification" in report.failed_checks


# ==============================================================================
# Check 13: Unauthorized Changes & Protected Paths Regression Tests
# ==============================================================================


def test_readiness_check13_rejects_protected_path() -> None:
    """Test Check 13 blocks candidates when a change modifies a protected path."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    protected_paths = [
        ".env",
        ".env.local",
        "config/keys/server.key",
        "a/b/.env.production",
        "id_rsa",
        "credentials.secret",
    ]

    for p in protected_paths:
        gen_result = {"changes": [{"path": p, "content": "MALICIOUS=true\n"}]}
        report = engine.evaluate(
            request=req,
            plan=MockPlan(),
            verification_report=MockVerificationReport(),
            review_report=MockReviewReport(),
            generation_result=gen_result,
            patch_content=VALID_PATCH_CONTENT,
        )
        assert report.is_release_ready is False, f"Expected blocked for {p}"
        assert "unauthorized_changes_check" in report.failed_checks, (
            f"Missing fail for {p}"
        )
        assert any("protected path" in b for b in report.blocking_reasons), (
            f"Missing blocker for {p}"
        )


def test_readiness_check13_rejects_out_of_scope_file() -> None:
    """Test Check 13 blocks changes outside authorized plan scope."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    class ScopedPlan:
        plan_id = "plan_01"
        files_to_modify = [type("FileChange", (), {"path": "src/app.py"})()]
        files_to_create: list[Any] = []
        tasks: list[Any] = []

    gen_result = {
        "changes": [{"path": "src/rogue_backdoor.py", "content": "import os\n"}]
    }
    report = engine.evaluate(
        request=req,
        plan=ScopedPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        generation_result=gen_result,
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "unauthorized_changes_check" in report.failed_checks
    assert any("outside authorized plan scope" in b for b in report.blocking_reasons)


def test_readiness_check13_passes_valid_authorized_changes() -> None:
    """Test Check 13 passes when changes are authorized and safe."""
    engine = ReleaseReadinessEngine()
    multi_patch = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-print('old')\n"
        "+print('ok')\n"
        "diff --git a/src/utils.py b/src/utils.py\n"
        "--- a/src/utils.py\n"
        "+++ b/src/utils.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-print('old_util')\n"
        "+print('util')\n"
    )
    req = make_approved_candidate()
    req.artifact_binding.patch_hash = compute_patch_sha256(multi_patch)
    req.decisions[0].associated_patch_hash = req.artifact_binding.patch_hash
    req.binding_seal = req.artifact_binding.compute_binding_seal()

    class ScopedPlan:
        plan_id = "plan_01"
        files_to_modify = [
            type("FileChange", (), {"path": "src/app.py"})(),
            type("FileChange", (), {"path": "src/utils.py"})(),
        ]
        files_to_create: list[Any] = []
        tasks: list[Any] = []

    gen_result = {
        "changes": [
            {"path": "src/app.py", "content": "print('ok')\n"},
            {"path": "src/utils.py", "content": "print('util')\n"},
        ]
    }
    report = engine.evaluate(
        request=req,
        plan=ScopedPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        generation_result=gen_result,
        patch_content=multi_patch,
    )
    assert report.is_release_ready is True
    assert "unauthorized_changes_check" in report.passed_checks
    assert "unauthorized_changes_check" not in report.failed_checks


def test_readiness_check13_fails_closed_on_missing_generation_result() -> None:
    """Test Check 13 fails closed when generation result evidence is absent."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()
    req.metadata = {}  # remove metadata generation result

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        generation_result=None,
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "unauthorized_changes_check" in report.failed_checks
    assert any(
        "Missing required generation result" in b for b in report.blocking_reasons
    )


def test_readiness_check13_fails_closed_on_empty_change_list() -> None:
    """Test Check 13 fails closed when change list is empty."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    gen_result = {"changes": []}
    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        generation_result=gen_result,
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "unauthorized_changes_check" in report.failed_checks
    assert any("empty" in b.lower() for b in report.blocking_reasons)


def test_readiness_check13_fails_closed_on_malformed_change_record() -> None:
    """Test Check 13 fails closed when change records are malformed."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    malformed_cases = [
        {"changes": [{"invalid_key": 123}]},
        {"changes": [""]},
        {"changes": "not_a_list"},
    ]

    for gen_result in malformed_cases:
        report = engine.evaluate(
            request=req,
            plan=MockPlan(),
            verification_report=MockVerificationReport(),
            review_report=MockReviewReport(),
            generation_result=gen_result,
            patch_content=VALID_PATCH_CONTENT,
        )
        assert report.is_release_ready is False
        assert "unauthorized_changes_check" in report.failed_checks


# ==============================================================================
# Check 11: Exact Patch Cryptographic Integrity Regression Tests
# ==============================================================================


def test_readiness_check11_fails_when_patch_content_missing() -> None:
    """Check 11 must never fall back to binding.patch_hash or trust caller hash."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    # Even if current_patch_hash matches binding.patch_hash, missing patch_content fails
    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        current_patch_hash=req.artifact_binding.patch_hash,
        patch_content=None,
    )
    assert report.is_release_ready is False
    assert "artifact_hash_match" in report.failed_checks
    assert any("Missing patch content" in b for b in report.blocking_reasons)


def test_readiness_check11_fails_on_empty_or_mismatched_patch_content() -> None:
    """Check 11 rejects empty, whitespace, and tampered patch_content."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()

    for bad_patch in ["", "   \n", VALID_PATCH_CONTENT + "# tampered\n"]:
        report = engine.evaluate(
            request=req,
            plan=MockPlan(),
            verification_report=MockVerificationReport(),
            review_report=MockReviewReport(),
            patch_content=bad_patch,
        )
        assert report.is_release_ready is False
        assert "artifact_hash_match" in report.failed_checks


def test_readiness_check11_fails_on_malformed_binding_hash() -> None:
    """Check 11 rejects malformed approved patch_hash values."""
    engine = ReleaseReadinessEngine()
    req = make_approved_candidate()
    req.artifact_binding.patch_hash = "malformed-not-hex"

    report = engine.evaluate(
        request=req,
        plan=MockPlan(),
        verification_report=MockVerificationReport(),
        review_report=MockReviewReport(),
        patch_content=VALID_PATCH_CONTENT,
    )
    assert report.is_release_ready is False
    assert "artifact_hash_match" in report.failed_checks
