"""Authorization policies and permission enforcement engine."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from backend.app.approval.exceptions import (
    ApprovalPolicyViolationError,
    ConflictingDecisionError,
    IdentityVerificationError,
    RepositoryPermissionError,
    SeparationOfDutiesError,
    UnauthorizedApproverError,
)
from backend.app.approval.identity import (
    IdentityProvider,
    LocalTestIdentityProvider,
    ProductionIdentityProvider,
    RepositoryPermission,
    UserIdentity,
)
from backend.app.approval.models import (
    ApprovalRequest,
    ApprovalRole,
    ApprovalStatus,
    DecisionOutcome,
)
from backend.app.core.config import settings

if TYPE_CHECKING:
    from backend.app.approval.identity_store import SqliteIdentityStore

logger = logging.getLogger(__name__)


class AuthorizationDecision(BaseModel):
    """Result of an authorization evaluation."""

    allowed: bool = Field(description="True if action is permitted")
    reason: str = Field(description="Explanation of authorization decision")
    violations: list[str] = Field(
        default_factory=list, description="Specific violation details if denied"
    )


class AuthorizationEngine:
    """Enforces role-based, repository-level, and separation-of-duties authorization."""

    def __init__(
        self,
        identity_provider: IdentityProvider | None = None,
        identity_store: SqliteIdentityStore | None = None,
    ) -> None:
        if identity_provider is not None:
            self._identity_provider = identity_provider
        elif settings.is_production or settings.OIDC_ENABLED:
            self._identity_provider = ProductionIdentityProvider(
                identity_store=identity_store
            )
        else:
            self._identity_provider = LocalTestIdentityProvider()
        self._identity_store = identity_store or getattr(
            self._identity_provider, "_identity_store", None
        )

    def _audit_denial(
        self,
        actor: UserIdentity,
        reason: str,
        *,
        action: str,
        repository_id: str | None = None,
    ) -> None:
        """Persist permission-denial audit without ever allowing denial bypass."""
        if not actor.is_authenticated or self._identity_store is None:
            return
        try:
            self._identity_store.record_audit_event(
                event_type="permission_denied",
                actor_id=actor.actor_id,
                outcome="denied",
                reason=reason,
                metadata={"action": action, "repository_id": repository_id},
            )
        except Exception:
            # Never permit audit failures to suppress authorization enforcement
            logger.debug(
                "Audit persistence failed during permission denial.", exc_info=True
            )

    @property
    def identity_provider(self) -> IdentityProvider:
        return self._identity_provider

    @identity_provider.setter
    def identity_provider(self, provider: IdentityProvider) -> None:
        self._identity_provider = provider

    def check_can_request_approval(
        self, actor: UserIdentity, repository_id: str
    ) -> AuthorizationDecision:
        """Verify actor has authority to create an approval request for a repo."""
        if not actor.is_authenticated:
            return AuthorizationDecision(
                allowed=False,
                reason="Actor identity is not authenticated",
                violations=["Unauthenticated actor"],
            )

        has_repo_write = actor.has_repo_permission(
            repository_id, RepositoryPermission.WRITE
        )
        if actor.auth_provider == "keycloak":
            if not has_repo_write:
                msg = (
                    f"Actor '{actor.actor_id}' lacks write permission "
                    f"for repository '{repository_id}'."
                )
                return AuthorizationDecision(
                    allowed=False, reason=msg, violations=[msg]
                )
            return AuthorizationDecision(
                allowed=True, reason="Actor authorized to request approval"
            )

        has_req_role = (
            actor.has_role(ApprovalRole.REQUESTER)
            or actor.has_role(ApprovalRole.APPROVER)
            or actor.has_role(ApprovalRole.ADMIN)
        )

        if not (has_repo_write or has_req_role):
            msg = (
                f"Actor '{actor.actor_id}' lacks write permission or requester role "
                f"for repository '{repository_id}'."
            )
            return AuthorizationDecision(allowed=False, reason=msg, violations=[msg])

        return AuthorizationDecision(
            allowed=True, reason="Actor authorized to request approval"
        )

    def check_can_decide(
        self,
        actor: UserIdentity,
        request: ApprovalRequest,
        outcome: DecisionOutcome,
    ) -> AuthorizationDecision:
        """Verify actor is permitted to submit an approval decision."""
        violations: list[str] = []

        if not actor.is_authenticated:
            return AuthorizationDecision(
                allowed=False,
                reason="Actor identity is not authenticated",
                violations=["Unauthenticated actor"],
            )

        policy = request.approval_policy

        # 1. Separation of Duties check
        if (
            policy.separation_of_duties
            and not policy.allow_self_approval
            and actor.actor_id == request.requested_by
        ):
            msg = (
                f"Separation of duties violation: requester '{actor.actor_id}' "
                "cannot decide or approve their own change request."
            )
            return AuthorizationDecision(allowed=False, reason=msg, violations=[msg])

        # 2. Role authorization check
        if outcome == DecisionOutcome.APPROVED:
            has_role = any(actor.has_role(r) for r in policy.required_roles)
            allow_admin_role = actor.auth_provider != "keycloak" and actor.has_role(
                ApprovalRole.ADMIN
            )
            if not has_role and not allow_admin_role:
                msg = (
                    f"Actor '{actor.actor_id}' lacks required role among "
                    f"{[r.value for r in policy.required_roles]} to approve."
                )
                violations.append(msg)

        # 3. Repository-level permission check
        required_perm = (
            RepositoryPermission.APPROVE
            if outcome == DecisionOutcome.APPROVED
            else RepositoryPermission.TRIAGE
        )
        if not actor.has_repo_permission(request.repository_id, required_perm):
            msg = (
                f"Actor '{actor.actor_id}' lacks '{required_perm.value}' "
                f"permission on repository '{request.repository_id}'."
            )
            violations.append(msg)

        # 4. Duplicate decision check
        for d in request.decisions:
            if d.actor_id == actor.actor_id and d.outcome == outcome:
                msg = (
                    f"Actor '{actor.actor_id}' has already submitted an identical "
                    f"decision with outcome '{outcome.value}'."
                )
                violations.append(msg)
                break

        if violations:
            return AuthorizationDecision(
                allowed=False,
                reason="Authorization denied: " + "; ".join(violations),
                violations=violations,
            )

        return AuthorizationDecision(
            allowed=True,
            reason=(
                f"Actor '{actor.actor_id}' authorized to submit outcome "
                f"'{outcome.value}'"
            ),
        )

    def check_can_revoke(
        self, actor: UserIdentity, request: ApprovalRequest
    ) -> AuthorizationDecision:
        """Verify actor has authority to revoke an approved request."""
        if not actor.is_authenticated:
            return AuthorizationDecision(
                allowed=False,
                reason="Actor identity is not authenticated",
                violations=["Unauthenticated actor"],
            )

        # Admins or repo admins can always revoke (for Keycloak, requires explicit
        # repository admin permission or prior approver status — no global bypass)
        if (
            actor.auth_provider != "keycloak" and actor.has_role(ApprovalRole.ADMIN)
        ) or actor.has_repo_permission(
            request.repository_id, RepositoryPermission.ADMIN
        ):
            return AuthorizationDecision(
                allowed=True, reason="Administrator authorized to revoke approval"
            )

        # An approver who previously approved can revoke their approval
        prior_approver = any(
            d.actor_id == actor.actor_id and d.outcome == DecisionOutcome.APPROVED
            for d in request.decisions
        )
        if prior_approver:
            return AuthorizationDecision(
                allowed=True,
                reason="Prior approver authorized to revoke approval",
            )

        msg = (
            f"Actor '{actor.actor_id}' is not an administrator or a prior "
            "approver of this request and cannot revoke it."
        )
        return AuthorizationDecision(allowed=False, reason=msg, violations=[msg])

    def check_can_release(
        self, actor: UserIdentity, request: ApprovalRequest
    ) -> AuthorizationDecision:
        """Verify actor has authority to release an approved candidate."""
        violations: list[str] = []

        if not actor.is_authenticated:
            return AuthorizationDecision(
                allowed=False,
                reason="Actor identity is not authenticated",
                violations=["Unauthenticated actor"],
            )

        # 1. State must be APPROVED
        if request.status != ApprovalStatus.APPROVED:
            msg = (
                f"Release candidate is in status '{request.status.value}', "
                "not 'approved'. Release cannot proceed."
            )
            violations.append(msg)

        # 2. Explicit release operator role required (no automatic ADMIN release grant)
        if ApprovalRole.RELEASE_OPERATOR not in actor.roles:
            msg = f"Actor '{actor.actor_id}' lacks release_operator role."
            violations.append(msg)

        # 3. Repository release permission (even ADMIN must hold explicit release ACL)
        has_rel_perm = actor.has_repo_permission(
            request.repository_id, RepositoryPermission.RELEASE
        ) and (
            actor.auth_provider != "keycloak"
            or any(
                RepositoryPermission.RELEASE.value in perms
                or RepositoryPermission.ADMIN.value in perms
                for perms in (
                    actor.repository_permissions.get(request.repository_id, []),
                    actor.repository_permissions.get("*", []),
                )
            )
        )
        if not has_rel_perm:
            msg = (
                f"Actor '{actor.actor_id}' lacks release permission on "
                f"repository '{request.repository_id}'."
            )
            violations.append(msg)

        # 4. Separation of duties: requester cannot be the release operator
        policy = request.approval_policy
        if (
            policy.separation_of_duties
            and not policy.allow_self_approval
            and actor.actor_id == request.requested_by
        ):
            msg = (
                f"Separation of duties violation: requester '{actor.actor_id}' "
                "cannot authorize release of their own change."
            )
            violations.append(msg)

        if violations:
            return AuthorizationDecision(
                allowed=False,
                reason="Release authorization denied: " + "; ".join(violations),
                violations=violations,
            )

        return AuthorizationDecision(
            allowed=True,
            reason=f"Actor '{actor.actor_id}' authorized to execute release",
        )

    def enforce_can_request_approval(
        self, actor: UserIdentity, repository_id: str
    ) -> None:
        """Raise error if actor cannot request approval."""
        decision = self.check_can_request_approval(actor, repository_id)
        if not decision.allowed:
            if not actor.is_authenticated:
                raise IdentityVerificationError(decision.reason)
            self._audit_denial(
                actor,
                decision.reason,
                action="request_approval",
                repository_id=repository_id,
            )
            raise RepositoryPermissionError(decision.reason)

    def enforce_can_decide(
        self,
        actor: UserIdentity,
        request: ApprovalRequest,
        outcome: DecisionOutcome,
    ) -> None:
        """Raise error if actor cannot submit decision."""
        decision = self.check_can_decide(actor, request, outcome)
        if not decision.allowed:
            if not actor.is_authenticated:
                raise IdentityVerificationError(decision.reason)
            self._audit_denial(
                actor,
                decision.reason,
                action=f"decide_{outcome.value}",
                repository_id=request.repository_id,
            )
            for v in decision.violations:
                if "Separation of duties" in v:
                    raise SeparationOfDutiesError(v)
                if "identical decision" in v:
                    raise ConflictingDecisionError(v)
                if "lacks required role" in v:
                    raise UnauthorizedApproverError(v)
                if "lacks" in v and "permission on repository" in v:
                    raise RepositoryPermissionError(v)
            raise UnauthorizedApproverError(decision.reason)

    def enforce_can_revoke(self, actor: UserIdentity, request: ApprovalRequest) -> None:
        """Raise error if actor cannot revoke approval."""
        decision = self.check_can_revoke(actor, request)
        if not decision.allowed:
            if not actor.is_authenticated:
                raise IdentityVerificationError(decision.reason)
            self._audit_denial(
                actor,
                decision.reason,
                action="revoke",
                repository_id=request.repository_id,
            )
            raise UnauthorizedApproverError(decision.reason)

    def enforce_can_release(
        self, actor: UserIdentity, request: ApprovalRequest
    ) -> None:
        """Raise error if actor cannot authorize release."""
        decision = self.check_can_release(actor, request)
        if not decision.allowed:
            if not actor.is_authenticated:
                raise IdentityVerificationError(decision.reason)
            self._audit_denial(
                actor,
                decision.reason,
                action="release",
                repository_id=request.repository_id,
            )
            for v in decision.violations:
                if "not 'approved'" in v:
                    raise ApprovalPolicyViolationError(v)
                if "Separation of duties" in v:
                    raise SeparationOfDutiesError(v)
                if "lacks release permission" in v:
                    raise RepositoryPermissionError(v)
            raise UnauthorizedApproverError(decision.reason)

    @staticmethod
    def _has_canonical_repo_permission(
        actor: UserIdentity,
        repository_id: str,
        required_permission: RepositoryPermission,
    ) -> bool:
        """Check explicit repo ACL with safe path normalization and no traversal."""
        clean_repo = (repository_id or "").strip()
        if not clean_repo or "\x00" in clean_repo:
            return False

        # Reject explicit parent-directory traversal segments in raw identifiers
        normalized_parts = clean_repo.replace("\\", "/").split("/")
        looks_like_path = (
            os.path.isabs(clean_repo)
            or "\\" in clean_repo
            or clean_repo.startswith("./")
            or clean_repo.startswith(".\\")
            or clean_repo == "."
            or (len(clean_repo) >= 2 and clean_repo[1] == ":")
        )
        if not looks_like_path and ".." in normalized_parts:
            return False

        if not looks_like_path:
            return actor.has_repo_permission(clean_repo, required_permission)

        try:
            resolved_target = Path(clean_repo).resolve()
        except (OSError, ValueError):
            return False

        resolved_str = str(resolved_target)
        if actor.has_repo_permission(resolved_str, required_permission):
            return True

        # Only compare resolved paths against permission keys that are themselves
        # explicit filesystem paths (or wildcard '*') so logical IDs cannot
        # alias local directories by coincidence.
        if actor.has_repo_permission("*", required_permission):
            return True

        for key in actor.repository_permissions:
            if key == "*":
                continue
            key_is_path = (
                os.path.isabs(key)
                or "\\" in key
                or key.startswith("./")
                or key.startswith(".\\")
                or (len(key) >= 2 and key[1] == ":")
            )
            if not key_is_path:
                continue
            try:
                if Path(key).resolve() == resolved_target and actor.has_repo_permission(
                    key, required_permission
                ):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def check_repository_permission(
        self,
        actor: UserIdentity,
        repository_id: str,
        required_permission: RepositoryPermission,
        *,
        action_label: str = "access",
    ) -> AuthorizationDecision:
        """Verify explicit per-repository permission using centralized engine rules.

        External OIDC (Keycloak) identities—including ADMIN—never receive
        implicit repository permissions.
        """
        if not actor.is_authenticated:
            return AuthorizationDecision(
                allowed=False,
                reason="Actor identity is not authenticated",
                violations=["Unauthenticated actor"],
            )

        clean_repo = (repository_id or "").strip()
        if not clean_repo:
            return AuthorizationDecision(
                allowed=False,
                reason=(
                    f"Repository identifier is required for "
                    f"{action_label} authorization"
                ),
                violations=["Missing repository identifier"],
            )

        if actor.auth_provider != "keycloak" and ApprovalRole.ADMIN in actor.roles:
            return AuthorizationDecision(
                allowed=True,
                reason=(
                    f"System administrator '{actor.actor_id}' authorized to "
                    f"{action_label} repository '{clean_repo}'"
                ),
            )

        if self._has_canonical_repo_permission(actor, clean_repo, required_permission):
            return AuthorizationDecision(
                allowed=True,
                reason=(
                    f"Actor '{actor.actor_id}' authorized "
                    f"({required_permission.value}) "
                    f"for repository '{clean_repo}'"
                ),
            )

        msg = (
            f"Actor '{actor.actor_id}' lacks '{required_permission.value}' permission "
            f"for repository '{clean_repo}'."
        )
        return AuthorizationDecision(allowed=False, reason=msg, violations=[msg])

    def enforce_repository_permission(
        self,
        actor: UserIdentity,
        repository_id: str,
        required_permission: RepositoryPermission,
        *,
        action_label: str,
    ) -> None:
        """Enforce centralized repository permission and audit denials."""
        decision = self.check_repository_permission(
            actor,
            repository_id,
            required_permission,
            action_label=action_label,
        )
        if not decision.allowed:
            if not actor.is_authenticated:
                raise IdentityVerificationError(decision.reason)
            self._audit_denial(
                actor,
                decision.reason,
                action=action_label,
                repository_id=repository_id,
            )
            raise RepositoryPermissionError(decision.reason)

    def check_can_write_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> AuthorizationDecision:
        """Verify actor holds explicit WRITE permission on a repository."""
        return self.check_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.WRITE,
            action_label="write_repository",
        )

    def enforce_can_write_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> None:
        """Raise RepositoryPermissionError unless actor holds repo WRITE access."""
        self.enforce_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.WRITE,
            action_label="write_repository",
        )

    def check_can_execute_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> AuthorizationDecision:
        """Verify actor holds explicit execution-capable (WRITE) permission on a repo.

        Distinct from READ, TRIAGE, APPROVE, and RELEASE permissions; Keycloak
        ADMIN cannot bypass explicit repository ACLs.
        """
        return self.check_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.WRITE,
            action_label="execute_repository",
        )

    def enforce_can_execute_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> None:
        """Raise RepositoryPermissionError unless actor is authorized to execute."""
        self.enforce_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.WRITE,
            action_label="execute_repository",
        )

    def check_can_review_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> AuthorizationDecision:
        """Verify actor holds review permission (distinct from APPROVE/RELEASE)."""
        return self.check_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.TRIAGE,
            action_label="review_repository",
        )

    def enforce_can_review_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> None:
        """Raise RepositoryPermissionError unless actor is authorized to run reviews."""
        self.enforce_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.TRIAGE,
            action_label="review_repository",
        )

    def check_can_read_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> AuthorizationDecision:
        """Verify actor holds explicit read permission (or system ADMIN) for a repo."""
        return self.check_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.READ,
            action_label="read_repository",
        )

    def enforce_can_read_repository(
        self, actor: UserIdentity, repository_id: str
    ) -> None:
        """Raise authorization error if actor cannot read repository data."""
        self.enforce_repository_permission(
            actor,
            repository_id,
            RepositoryPermission.READ,
            action_label="read_repository",
        )
