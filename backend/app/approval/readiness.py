"""Release readiness evaluation engine and artifact validation."""

import hmac
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, computed_field

from backend.app.approval.artifact_vault import (
    ArtifactType,
    SqliteArtifactVault,
    StoredArtifact,
)
from backend.app.approval.exceptions import (
    ArtifactMismatchError,
    ArtifactVaultError,
)
from backend.app.approval.identity import UserIdentity
from backend.app.approval.integrity import (
    compute_patch_sha256,
    verify_patch_integrity,
)
from backend.app.approval.models import (
    ApprovalRequest,
    ApprovalStatus,
)
from backend.app.approval.policies import ApprovalPolicyEvaluator
from backend.app.core.diff import DiffParseError, parse_unified_diff
from backend.app.core.paths import PathValidationError, validate_repo_relative_path
from backend.app.planning.models import ChangeType


def _extract_authorized_plan_files(
    plan: Any,
    *,
    repo_root: Path | None = None,
) -> tuple[set[str], set[str], list[str]]:
    """Extract canonical authorized file paths from a trusted ImplementationPlan.

    Returns ``(authorized_modify_or_create_paths, authorized_delete_paths, errors)``.
    """
    authorized: set[str] = set()
    authorized_deletes: set[str] = set()
    errors: list[str] = []

    def _collect_item_path(item: Any) -> str | None:
        if isinstance(item, str):
            return item
        if isinstance(item, dict):
            val = item.get("path") or item.get("file_path")
            return str(val) if val is not None else None
        if hasattr(item, "path"):
            return str(item.path)
        if hasattr(item, "file_path"):
            return str(item.file_path)
        return None

    def _add_path(raw_path: str | None, *, target_set: set[str]) -> None:
        if not raw_path:
            return
        try:
            canon = validate_repo_relative_path(raw_path, repo_root=repo_root)
            target_set.add(canon)
        except PathValidationError as err:
            errors.append(f"Plan contains unsafe path '{raw_path}': {err}")

    if isinstance(plan, dict):
        files_to_modify = plan.get("files_to_modify") or []
        files_to_create = plan.get("files_to_create") or []
        files_to_delete = plan.get("files_to_delete") or []
        test_plan = plan.get("test_plan") or {}
        tasks = plan.get("tasks") or []
        extra_auth = plan.get("authorized_files") or []
        extra_target = plan.get("target_files") or []
    else:
        files_to_modify = getattr(plan, "files_to_modify", []) or []
        files_to_create = getattr(plan, "files_to_create", []) or []
        files_to_delete = getattr(plan, "files_to_delete", []) or []
        test_plan = getattr(plan, "test_plan", None)
        tasks = getattr(plan, "tasks", []) or []
        extra_auth = getattr(plan, "authorized_files", []) or []
        extra_target = getattr(plan, "target_files", []) or []

    for fc in files_to_modify:
        _add_path(_collect_item_path(fc), target_set=authorized)
    for fc in files_to_create:
        _add_path(_collect_item_path(fc), target_set=authorized)
    for fc in files_to_delete:
        _add_path(_collect_item_path(fc), target_set=authorized_deletes)

    if isinstance(test_plan, dict):
        for tf in test_plan.get("tests_to_modify") or []:
            _add_path(str(tf), target_set=authorized)
        for tf in test_plan.get("tests_to_add") or []:
            _add_path(str(tf), target_set=authorized)
    elif test_plan is not None:
        for tf in getattr(test_plan, "tests_to_modify", []) or []:
            _add_path(str(tf), target_set=authorized)
        for tf in getattr(test_plan, "tests_to_add", []) or []:
            _add_path(str(tf), target_set=authorized)

    for task in tasks:
        tf_list = (
            task.get("target_files", [])
            if isinstance(task, dict)
            else getattr(task, "target_files", [])
        ) or []
        for tf in tf_list:
            _add_path(str(tf), target_set=authorized)

    for tf in extra_auth:
        _add_path(str(tf), target_set=authorized)
    for tf in extra_target:
        _add_path(str(tf), target_set=authorized)

    return authorized, authorized_deletes, errors


def _extract_evidence_changes(
    evidence_obj: Any,
    *,
    repo_root: Path | None = None,
) -> tuple[list[tuple[str, ChangeType]], list[str]]:
    """Extract canonical ``(path, change_type)`` records from trusted evidence."""
    raw_changes: Any = None
    if isinstance(evidence_obj, dict):
        if "file_changes" in evidence_obj:
            raw_changes = evidence_obj["file_changes"]
        elif "changes" in evidence_obj:
            raw_changes = evidence_obj["changes"]
    elif hasattr(evidence_obj, "file_changes"):
        raw_changes = evidence_obj.file_changes
    elif hasattr(evidence_obj, "changes"):
        raw_changes = evidence_obj.changes
    elif isinstance(evidence_obj, list):
        raw_changes = evidence_obj

    if not isinstance(raw_changes, list) or len(raw_changes) == 0:
        return [], [
            "Malformed or empty change evidence: expected a non-empty list of changes."
        ]

    records: list[tuple[str, ChangeType]] = []
    errors: list[str] = []

    for item in raw_changes:
        if isinstance(item, dict):
            raw_path = item.get("path") or item.get("file_path")
            raw_type = item.get("change_type")
        elif hasattr(item, "path") or hasattr(item, "file_path"):
            raw_path = getattr(item, "path", None) or getattr(item, "file_path", None)
            raw_type = getattr(item, "change_type", None)
        elif isinstance(item, str):
            raw_path = item
            raw_type = None
        else:
            errors.append(f"Malformed change record: {type(item).__name__}")
            continue

        if not isinstance(raw_path, str) or not raw_path.strip():
            errors.append("Malformed change record: missing valid file path.")
            continue

        try:
            canon = validate_repo_relative_path(raw_path, repo_root=repo_root)
        except PathValidationError as err:
            errors.append(str(err))
            continue

        ctype = ChangeType.MODIFY
        if raw_type is not None:
            raw_type_str = (
                str(raw_type.value if hasattr(raw_type, "value") else raw_type)
                .strip()
                .lower()
            )
            if raw_type_str == ChangeType.CREATE.value:
                ctype = ChangeType.CREATE
            elif raw_type_str == ChangeType.DELETE.value:
                ctype = ChangeType.DELETE

        records.append((canon, ctype))

    return records, errors


class ReadinessStatus(StrEnum):
    """Overall release readiness verdict for a candidate."""

    READY = "ready"
    NOT_READY = "not_ready"
    BLOCKED = "blocked"
    REQUIRES_REVIEW = "requires_review"


class ReadinessCheck(BaseModel):
    """Detailed result of an individual readiness verification check."""

    check_name: str = Field(description="Name of the readiness check performed")
    passed: bool = Field(description="True if the check passed")
    severity: str = Field(
        default="blocking",
        description="Check severity: 'blocking', 'warning', or 'info'",
    )
    details: str = Field(description="Detailed explanation of check outcome")


class ReleaseReadinessReport(BaseModel):
    """Report certifying whether a release candidate is ready to ship."""

    candidate_id: str = Field(description="Release candidate identifier")
    approval_id: str | None = Field(
        default=None, description="Associated approval request identifier"
    )
    repository_id: str = Field(description="Target repository identifier or path")
    target_branch: str = Field(description="Target git branch intended for release")
    status: ReadinessStatus = Field(description="Overall readiness verdict")
    checks_performed: list[ReadinessCheck] = Field(
        default_factory=list, description="Ordered list of executed checks"
    )
    passed_checks: list[str] = Field(
        default_factory=list, description="Names of passed checks"
    )
    failed_checks: list[str] = Field(
        default_factory=list, description="Names of failed checks"
    )
    warnings: list[str] = Field(
        default_factory=list, description="Non-blocking warning messages"
    )
    blocking_reasons: list[str] = Field(
        default_factory=list, description="Fatal blockers preventing release"
    )
    required_approvals: int = Field(
        default=1, description="Minimum human approvals required"
    )
    obtained_approvals: int = Field(
        default=0, description="Count of valid human approvals obtained"
    )
    artifact_hashes: dict[str, str | None] = Field(
        default_factory=dict, description="Verified cryptographic artifact hashes"
    )
    checked_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        description="ISO 8601 evaluation timestamp",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_release_ready(self) -> bool:
        """True if candidate has successfully satisfied all readiness criteria."""
        return self.status == ReadinessStatus.READY


class ReleaseReadinessEngine:
    """Validates upstream artifacts, security reviews, and approvals."""

    def __init__(
        self,
        policy_evaluator: ApprovalPolicyEvaluator | None = None,
        artifact_vault: SqliteArtifactVault | None = None,
    ) -> None:
        self.policy_evaluator = policy_evaluator or ApprovalPolicyEvaluator()
        self.artifact_vault = artifact_vault

    def evaluate(
        self,
        request: ApprovalRequest,
        repository_path: str | Path | None = None,
        plan: Any = None,
        generation_result: Any = None,
        verification_report: Any = None,
        review_report: Any = None,
        repair_session: Any = None,
        current_patch_hash: str | None = None,
        current_review_hash: str | None = None,
        patch_content: str | None = None,
        repair_result: Any = None,
        artifact_vault: SqliteArtifactVault | None = None,
        actor: UserIdentity | None = None,
    ) -> ReleaseReadinessReport:
        """Execute all 13 readiness verification checks and generate report."""
        checks: list[ReadinessCheck] = []
        passed_names: list[str] = []
        failed_names: list[str] = []
        warnings: list[str] = []
        blockers: list[str] = []

        binding = request.artifact_binding
        policy = request.approval_policy
        active_vault = artifact_vault or self.artifact_vault

        repo_root: Path | None = None
        if repository_path is not None:
            candidate_root = Path(repository_path)
            if candidate_root.exists() and candidate_root.is_dir():
                repo_root = candidate_root.resolve()

        # Resolve trusted server-side vault artifact when available
        stored_artifact: StoredArtifact | None = None
        vault_error: str | None = None
        effective_patch_content = patch_content
        effective_plan = plan
        effective_generation_result = generation_result
        effective_repair_result = repair_result

        if active_vault is not None and (
            binding.artifact_id is not None or effective_patch_content is None
        ):
            try:
                stored_artifact = active_vault.get_artifact(
                    repository_id=request.repository_id,
                    artifact_id=binding.artifact_id,
                    candidate_id=(
                        request.release_candidate_id
                        if binding.artifact_id is None
                        else None
                    ),
                    artifact_version=(
                        binding.artifact_version
                        if binding.artifact_id is None
                        else None
                    ),
                    expected_patch_hash=binding.patch_hash,
                    actor=actor,
                )
            except (ArtifactVaultError, ArtifactMismatchError) as err:
                if binding.artifact_id is not None or effective_patch_content is None:
                    vault_error = str(err)

        if stored_artifact is not None:
            if binding.evidence_digest is not None and not hmac.compare_digest(
                stored_artifact.evidence_digest, binding.evidence_digest
            ):
                vault_error = (
                    "Vault artifact evidence_digest does not match approved binding."
                )
            if effective_patch_content is None:
                effective_patch_content = stored_artifact.patch_content
            elif effective_patch_content != stored_artifact.patch_content:
                vault_error = (
                    "Supplied patch_content differs byte-for-byte from stored "
                    "server-side vault artifact."
                )

            if effective_plan is None and stored_artifact.evidence.plan is not None:
                effective_plan = stored_artifact.evidence.plan
            if (
                effective_repair_result is None
                and stored_artifact.evidence.repair_result is not None
            ):
                effective_repair_result = stored_artifact.evidence.repair_result
            if (
                effective_generation_result is None
                and stored_artifact.evidence.generation_result is not None
            ):
                effective_generation_result = stored_artifact.evidence.generation_result

        # Check 1: Valid repository reference
        repo_valid = bool(request.repository_id and request.repository_id.strip())
        if repository_path:
            p = Path(repository_path)
            if not p.exists() or not p.is_dir():
                repo_valid = False
        if repo_valid:
            checks.append(
                ReadinessCheck(
                    check_name="repository_reference",
                    passed=True,
                    details=f"Valid repository target '{request.repository_id}'.",
                )
            )
            passed_names.append("repository_reference")
        else:
            msg = f"Invalid or missing repository reference '{request.repository_id}'."
            checks.append(
                ReadinessCheck(
                    check_name="repository_reference",
                    passed=False,
                    details=msg,
                )
            )
            failed_names.append("repository_reference")
            blockers.append(msg)

        # Check 2: Issue context
        if request.issue_id:
            checks.append(
                ReadinessCheck(
                    check_name="issue_context",
                    passed=True,
                    details=f"Associated issue context '{request.issue_id}' verified.",
                )
            )
            passed_names.append("issue_context")
        else:
            checks.append(
                ReadinessCheck(
                    check_name="issue_context",
                    passed=True,
                    severity="info",
                    details="Direct release candidate without issue tracking link.",
                )
            )
            passed_names.append("issue_context")

        # Check 3: Implementation plan verification
        if effective_plan is not None:
            plan_id = (
                effective_plan.get("plan_id") or effective_plan.get("id")
                if isinstance(effective_plan, dict)
                else getattr(effective_plan, "plan_id", None)
                or getattr(effective_plan, "id", None)
            )
            if plan_id and binding.plan_id and plan_id != binding.plan_id:
                msg = f"Plan ID mismatch: '{plan_id}' != '{binding.plan_id}'."
                checks.append(
                    ReadinessCheck(
                        check_name="plan_verification", passed=False, details=msg
                    )
                )
                failed_names.append("plan_verification")
                blockers.append(msg)
            else:
                checks.append(
                    ReadinessCheck(
                        check_name="plan_verification",
                        passed=True,
                        details="Implementation plan verified.",
                    )
                )
                passed_names.append("plan_verification")
        elif binding.plan_id:
            checks.append(
                ReadinessCheck(
                    check_name="plan_verification",
                    passed=True,
                    details=f"Bound plan ID '{binding.plan_id}' acknowledged.",
                )
            )
            passed_names.append("plan_verification")
        else:
            checks.append(
                ReadinessCheck(
                    check_name="plan_verification",
                    passed=True,
                    severity="info",
                    details="No formal implementation plan bound.",
                )
            )
            passed_names.append("plan_verification")

        # Check 4: Generation and patch validation
        gen_ok = True
        if effective_generation_result is not None:
            if isinstance(effective_generation_result, dict):
                val = effective_generation_result.get("validation")
                val_valid = val.get("valid", True) if isinstance(val, dict) else True
                gen_status = str(
                    effective_generation_result.get("status", "success")
                ).lower()
            else:
                val = getattr(effective_generation_result, "validation", None)
                val_valid = getattr(val, "valid", True) if val else True
                gen_status = str(
                    getattr(effective_generation_result, "status", "success")
                ).lower()
            if not val_valid or gen_status in ("failed", "error"):
                gen_ok = False
                msg = "Code generation artifacts or patch validation failed."
                checks.append(
                    ReadinessCheck(
                        check_name="generation_validation", passed=False, details=msg
                    )
                )
                failed_names.append("generation_validation")
                blockers.append(msg)
        if gen_ok:
            checks.append(
                ReadinessCheck(
                    check_name="generation_validation",
                    passed=True,
                    details="Generation and patch validation passed cleanly.",
                )
            )
            passed_names.append("generation_validation")

        # Check 5: Execution and verification report
        exec_ok = True
        if verification_report is not None:
            v_passed = getattr(verification_report, "verification_passed", True)
            f_list = getattr(verification_report, "failures", []) or []
            if not v_passed or f_list:
                resolved_by_repair = False
                if repair_session is not None:
                    r_state = str(
                        getattr(repair_session, "current_state", "")
                        or getattr(repair_session, "status", "")
                    ).lower()
                    if "succeeded" in r_state or "fixed" in r_state:
                        resolved_by_repair = True

                if not resolved_by_repair:
                    exec_ok = False
                    msg = "Execution verification failed: " + (
                        "; ".join(f_list) if f_list else "tests did not pass"
                    )
                    checks.append(
                        ReadinessCheck(
                            check_name="execution_verification",
                            passed=False,
                            details=msg,
                        )
                    )
                    failed_names.append("execution_verification")
                    blockers.append(msg)
        if exec_ok:
            checks.append(
                ReadinessCheck(
                    check_name="execution_verification",
                    passed=True,
                    details="Execution tests and verification confirmed passed.",
                )
            )
            passed_names.append("execution_verification")

        # Check 6: Unresolved repair failure check
        repair_ok = True
        if repair_session is not None:
            r_status = str(getattr(repair_session, "status", "")).lower()
            if r_status in ("failed", "unresolved", "abandoned"):
                repair_ok = False
                msg = f"Unresolved automatic repair detected: status '{r_status}'."
                checks.append(
                    ReadinessCheck(
                        check_name="repair_status", passed=False, details=msg
                    )
                )
                failed_names.append("repair_status")
                blockers.append(msg)
        if repair_ok:
            checks.append(
                ReadinessCheck(
                    check_name="repair_status",
                    passed=True,
                    details="No active or unresolved repair failures.",
                )
            )
            passed_names.append("repair_status")

        # Check 7: Completed Sprint 7 review report presence
        if review_report is not None or binding.review_id is not None:
            checks.append(
                ReadinessCheck(
                    check_name="review_report_presence",
                    passed=True,
                    details="Sprint 7 code review report present.",
                )
            )
            passed_names.append("review_report_presence")
        else:
            msg = "Missing mandatory Sprint 7 code review report."
            checks.append(
                ReadinessCheck(
                    check_name="review_report_presence", passed=False, details=msg
                )
            )
            failed_names.append("review_report_presence")
            blockers.append(msg)

        # Check 8: No critical review findings or blockers
        crit_ok = True
        if review_report is not None:
            summary = getattr(review_report, "summary", None)
            crit_count = getattr(summary, "critical_count", 0) if summary else 0
            rev_blockers = getattr(review_report, "blockers", []) or []
            if crit_count > 0 or rev_blockers:
                crit_ok = False
                msg = (
                    f"Code review contains {crit_count} critical finding(s) "
                    f"and {len(rev_blockers)} blocker(s)."
                )
                checks.append(
                    ReadinessCheck(
                        check_name="critical_findings_check", passed=False, details=msg
                    )
                )
                failed_names.append("critical_findings_check")
                blockers.append(msg)
        if request.blocking_reasons:
            crit_ok = False
            for b in request.blocking_reasons:
                blockers.append(b)
            blocker_summary = "; ".join(request.blocking_reasons)
            checks.append(
                ReadinessCheck(
                    check_name="active_request_blockers",
                    passed=False,
                    details=f"Request contains active blockers: {blocker_summary}",
                )
            )
            failed_names.append("active_request_blockers")
        if crit_ok and not request.blocking_reasons:
            checks.append(
                ReadinessCheck(
                    check_name="critical_findings_check",
                    passed=True,
                    details="Zero critical security or review blockers detected.",
                )
            )
            passed_names.append("critical_findings_check")

        # Check 9: Required human approvals present & cryptographically bound
        pol_eval = self.policy_evaluator.evaluate(request)
        obtained_approvals = pol_eval.approved_count
        required_approvals = policy.minimum_approvers
        if pol_eval.is_approved and obtained_approvals >= required_approvals:
            checks.append(
                ReadinessCheck(
                    check_name="human_approvals_count",
                    passed=True,
                    details=(
                        f"Obtained {obtained_approvals}/{required_approvals} "
                        "cryptographically bound human approval(s)."
                    ),
                )
            )
            passed_names.append("human_approvals_count")
        else:
            reason_suffix = (
                f" ({'; '.join(pol_eval.violations)})" if pol_eval.violations else ""
            )
            msg = (
                f"Insufficient valid human approvals: "
                f"{obtained_approvals}/{required_approvals} "
                f"obtained from authorized roles{reason_suffix}."
            )
            checks.append(
                ReadinessCheck(
                    check_name="human_approvals_count", passed=False, details=msg
                )
            )
            failed_names.append("human_approvals_count")
            blockers.append(msg)

        # Check 10: Approval request status is APPROVED
        if request.status == ApprovalStatus.APPROVED:
            checks.append(
                ReadinessCheck(
                    check_name="approval_status_valid",
                    passed=True,
                    details="Approval request is currently in 'approved' status.",
                )
            )
            passed_names.append("approval_status_valid")
        else:
            msg = (
                f"Approval request is in status '{request.status.value}', "
                "not 'approved'."
            )
            checks.append(
                ReadinessCheck(
                    check_name="approval_status_valid", passed=False, details=msg
                )
            )
            failed_names.append("approval_status_valid")
            blockers.append(msg)

        # Check 11: Artifact hashes & binding seal match exact UTF-8 bytes
        hash_ok = True
        if not request.verify_binding_seal():
            hash_ok = False
            msg = (
                "Approval request artifact_binding integrity seal is invalid or "
                "was modified after binding."
            )
            checks.append(
                ReadinessCheck(
                    check_name="artifact_hash_match", passed=False, details=msg
                )
            )
            failed_names.append("artifact_hash_match")
            blockers.append(msg)
        elif vault_error is not None:
            hash_ok = False
            checks.append(
                ReadinessCheck(
                    check_name="artifact_hash_match", passed=False, details=vault_error
                )
            )
            failed_names.append("artifact_hash_match")
            blockers.append(vault_error)
        elif effective_patch_content is None:
            hash_ok = False
            if current_patch_hash is not None and not hmac.compare_digest(
                current_patch_hash.strip().lower(),
                str(binding.patch_hash).strip().lower(),
            ):
                msg = (
                    "Current patch hash does not match bound approval patch hash, "
                    "and actual patch content is missing."
                )
            else:
                msg = (
                    "Missing patch content: cannot cryptographically verify patch "
                    "integrity against bound approval patch hash."
                )
            checks.append(
                ReadinessCheck(
                    check_name="artifact_hash_match", passed=False, details=msg
                )
            )
            failed_names.append("artifact_hash_match")
            blockers.append(msg)
        else:
            try:
                computed_patch_hash = verify_patch_integrity(
                    effective_patch_content, binding.patch_hash
                )
            except ArtifactMismatchError as err:
                hash_ok = False
                msg = str(err)
                checks.append(
                    ReadinessCheck(
                        check_name="artifact_hash_match", passed=False, details=msg
                    )
                )
                failed_names.append("artifact_hash_match")
                blockers.append(msg)
            else:
                if current_patch_hash is not None and not hmac.compare_digest(
                    current_patch_hash.strip().lower(), computed_patch_hash
                ):
                    hash_ok = False
                    msg = (
                        "Provided current_patch_hash does not match computed "
                        "SHA-256 of patch content."
                    )
                    checks.append(
                        ReadinessCheck(
                            check_name="artifact_hash_match",
                            passed=False,
                            details=msg,
                        )
                    )
                    failed_names.append("artifact_hash_match")
                    blockers.append(msg)

        if current_review_hash and binding.review_hash:
            if not hmac.compare_digest(
                current_review_hash.strip().lower(),
                binding.review_hash.strip().lower(),
            ):
                hash_ok = False
                msg = "Current review hash does not match bound approval review hash."
                checks.append(
                    ReadinessCheck(
                        check_name="artifact_hash_match", passed=False, details=msg
                    )
                )
                if "artifact_hash_match" not in failed_names:
                    failed_names.append("artifact_hash_match")
                blockers.append(msg)
        if hash_ok:
            checks.append(
                ReadinessCheck(
                    check_name="artifact_hash_match",
                    passed=True,
                    details=(
                        "All bound artifact hashes and exact patch digest verified."
                    ),
                )
            )
            passed_names.append("artifact_hash_match")

        # Check 12: Target branch and base revision valid
        branch_ok = False
        target_br = binding.target_branch
        for pattern in policy.allowed_target_branches:
            if pattern.endswith("*") and target_br.startswith(pattern[:-1]):
                branch_ok = True
                break
            elif pattern == target_br:
                branch_ok = True
                break
        if branch_ok:
            checks.append(
                ReadinessCheck(
                    check_name="target_branch_valid",
                    passed=True,
                    details=f"Target branch '{target_br}' allowed by policy.",
                )
            )
            passed_names.append("target_branch_valid")
        else:
            msg = (
                f"Target branch '{target_br}' is not permitted by policy "
                f"patterns {policy.allowed_target_branches}."
            )
            checks.append(
                ReadinessCheck(
                    check_name="target_branch_valid", passed=False, details=msg
                )
            )
            failed_names.append("target_branch_valid")
            blockers.append(msg)

        # Check 13: Actual patch inspection, canonical path safety & trusted scope
        # Never trust caller-controlled request.metadata["generation_result"].
        check13_errors: list[str] = []

        if effective_patch_content is None:
            check13_errors.append(
                "Missing patch content: cannot inspect diff file scope."
            )

        parsed_diff = None
        if effective_patch_content is not None:
            try:
                parsed_diff = parse_unified_diff(
                    effective_patch_content,
                    allow_deletes=True,
                    allow_binary=False,
                )
                # Re-verify parsed paths against repository root if available
                if repo_root is not None:
                    for diff_path in parsed_diff.paths:
                        validate_repo_relative_path(diff_path, repo_root=repo_root)
            except (DiffParseError, PathValidationError) as err:
                check13_errors.append(f"Unified diff inspection failed: {err}")

        # Verify authorized plan presence and extract canonical scope
        authorized_files: set[str] = set()
        authorized_deletes: set[str] = set()
        if effective_plan is None:
            check13_errors.append(
                "Missing trusted implementation plan: cannot verify file scope."
            )
        else:
            authorized_files, authorized_deletes, plan_path_errors = (
                _extract_authorized_plan_files(effective_plan, repo_root=repo_root)
            )
            check13_errors.extend(plan_path_errors)
            if not authorized_files and not authorized_deletes:
                check13_errors.append(
                    "Implementation plan defines no authorized target files."
                )

        # Select active trusted evidence (repair evidence supersedes generation)
        is_repaired_artifact = (
            stored_artifact is not None
            and stored_artifact.artifact_type == ArtifactType.REPAIRED_PATCH
        )
        active_evidence: Any = None
        if effective_repair_result is not None:
            active_evidence = effective_repair_result
            if isinstance(effective_repair_result, dict):
                rep_patch = effective_repair_result.get("patch_content")
                if isinstance(rep_patch, str) and effective_patch_content is not None:
                    if not hmac.compare_digest(
                        compute_patch_sha256(rep_patch),
                        compute_patch_sha256(effective_patch_content),
                    ):
                        check13_errors.append(
                            "Repair evidence patch_content does not match active patch."
                        )
            elif hasattr(effective_repair_result, "patch_content"):
                rep_patch = getattr(effective_repair_result, "patch_content", None)
                if (
                    isinstance(rep_patch, str)
                    and rep_patch
                    and effective_patch_content is not None
                ):
                    if not hmac.compare_digest(
                        compute_patch_sha256(rep_patch),
                        compute_patch_sha256(effective_patch_content),
                    ):
                        check13_errors.append(
                            "Repair evidence patch_content does not match active patch."
                        )
        elif is_repaired_artifact:
            check13_errors.append(
                "Missing repair evidence for repaired patch artifact: "
                "cannot rely on stale generation evidence."
            )
        elif effective_generation_result is not None:
            active_evidence = effective_generation_result
            gen_patch = (
                effective_generation_result.get("patch_content")
                if isinstance(effective_generation_result, dict)
                else getattr(effective_generation_result, "patch_content", None)
            )
            if (
                isinstance(gen_patch, str)
                and gen_patch
                and effective_patch_content is not None
                and not hmac.compare_digest(
                    compute_patch_sha256(gen_patch),
                    compute_patch_sha256(effective_patch_content),
                )
            ):
                check13_errors.append(
                    "Stale generation evidence detected: patch_content differs from "
                    "generation_result without matching repair evidence."
                )
        else:
            check13_errors.append(
                "Missing required generation result or repair evidence: "
                "cannot verify change authorization."
            )

        evidence_records: list[tuple[str, ChangeType]] = []
        if active_evidence is not None:
            evidence_records, ev_errors = _extract_evidence_changes(
                active_evidence, repo_root=repo_root
            )
            check13_errors.extend(ev_errors)

        # Cross-check parsed diff paths, evidence paths, and plan authorization
        if parsed_diff is not None and not check13_errors:
            evidence_paths = {p for p, _ in evidence_records}
            evidence_deletes = {
                p for p, ctype in evidence_records if ctype == ChangeType.DELETE
            }
            diff_paths = set(parsed_diff.paths)

            for file_change in parsed_diff.files:
                if (
                    file_change.change_type == ChangeType.DELETE
                    and file_change.path not in authorized_deletes
                ):
                    check13_errors.append(
                        f"Unauthorized file deletion in diff: '{file_change.path}'"
                    )

            for del_path in evidence_deletes:
                if del_path not in authorized_deletes:
                    check13_errors.append(
                        f"Unauthorized file deletion in change evidence: '{del_path}'"
                    )

            for dpath in sorted(diff_paths):
                if dpath not in evidence_paths:
                    check13_errors.append(
                        f"Diff modifies '{dpath}' which is absent from trusted "
                        "generation/repair evidence."
                    )
                if dpath not in authorized_files and dpath not in authorized_deletes:
                    check13_errors.append(
                        f"Diff touches '{dpath}' outside authorized plan scope."
                    )

            for epath in sorted(evidence_paths):
                if epath not in authorized_files and epath not in authorized_deletes:
                    check13_errors.append(
                        f"Proposed change '{epath}' is outside authorized plan scope."
                    )
                if epath not in diff_paths:
                    check13_errors.append(
                        f"Trusted evidence references '{epath}' which is missing "
                        "from the verified unified diff."
                    )

        if check13_errors:
            msg = "; ".join(check13_errors)
            checks.append(
                ReadinessCheck(
                    check_name="unauthorized_changes_check",
                    passed=False,
                    details=msg,
                )
            )
            failed_names.append("unauthorized_changes_check")
            blockers.append(msg)
        else:
            file_count = len(parsed_diff.files) if parsed_diff is not None else 0
            checks.append(
                ReadinessCheck(
                    check_name="unauthorized_changes_check",
                    passed=True,
                    details=(
                        f"All {file_count} verified diff file change(s) cross-checked "
                        "against trusted evidence and authorized plan scope."
                    ),
                )
            )
            passed_names.append("unauthorized_changes_check")

        # Determine overall readiness status
        if len(failed_names) == 0 and len(blockers) == 0:
            status = ReadinessStatus.READY
        elif (
            "review_report_presence" in failed_names
            or "critical_findings_check" in failed_names
        ):
            status = (
                ReadinessStatus.BLOCKED if blockers else ReadinessStatus.REQUIRES_REVIEW
            )
        elif request.status in (ApprovalStatus.BLOCKED, ApprovalStatus.REJECTED):
            status = ReadinessStatus.BLOCKED
        else:
            status = ReadinessStatus.NOT_READY

        return ReleaseReadinessReport(
            candidate_id=request.release_candidate_id,
            approval_id=request.approval_id,
            repository_id=request.repository_id,
            target_branch=binding.target_branch,
            status=status,
            checks_performed=checks,
            passed_checks=passed_names,
            failed_checks=failed_names,
            warnings=warnings,
            blocking_reasons=blockers,
            required_approvals=required_approvals,
            obtained_approvals=obtained_approvals,
            artifact_hashes={
                "patch_hash": binding.patch_hash,
                "review_hash": binding.review_hash,
                "plan_hash": binding.plan_hash,
                "verification_hash": binding.verification_hash,
            },
        )
