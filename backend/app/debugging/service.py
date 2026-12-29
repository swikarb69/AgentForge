"""Debugging service providing API orchestration and session management."""

from pathlib import Path
from typing import Any

from backend.app.debugging.models import (
    RepairAttempt,
    RepairRequest,
    RepairResult,
)
from backend.app.debugging.repair_controller import BoundedRepairController
from backend.app.execution.models import VerificationReport
from backend.app.execution.service import ExecutionService
from backend.app.generation.service import GenerationService
from backend.app.planning.models import ImplementationPlan


class DebuggingService:
    """Coordinates automated debugging, repair lifecycle, and state query API."""

    def __init__(
        self,
        controller: BoundedRepairController | None = None,
        execution_service: ExecutionService | None = None,
        generation_service: GenerationService | None = None,
        governance_store: Any | None = None,
    ) -> None:
        self.execution_service = execution_service or ExecutionService()
        self.generation_service = generation_service
        self.governance_store = governance_store
        self.controller = controller or BoundedRepairController(
            execution_service=self.execution_service
        )
        self._repairs: dict[str, RepairResult] = {}

    def get_repair(self, repair_id: str) -> RepairResult | None:
        """Retrieve stored repair result by ID."""
        return self._repairs.get(repair_id)

    def get_repair_repository(
        self,
        repair_id: str,
        *,
        governance_store: Any | None = None,
    ) -> str | None:
        """Return repository path for a repair run, consulting persistent ownership."""
        repair = self._repairs.get(repair_id)
        if repair is not None:
            return repair.repository_path
        active_store = governance_store or self.governance_store
        if active_store is not None:
            owned = active_store.get_resource_ownership("repair", repair_id)
            if owned is not None:
                return str(owned[0])
        return None

    def list_repairs(self) -> list[RepairResult]:
        """List all stored repair run results."""
        return list(self._repairs.values())

    def get_repair_history(self, repair_id: str) -> list[RepairAttempt] | None:
        """Retrieve attempt history and audit transitions for a repair run."""
        repair = self._repairs.get(repair_id)
        if not repair:
            return None
        return repair.attempts

    async def aclose(self) -> None:
        """Close provider resources held by debugging repair components."""
        engine = getattr(self.controller, "repair_proposal_engine", None)
        provider = getattr(engine, "provider", None)
        if provider is not None:
            aclose = getattr(provider, "aclose", None)
            if callable(aclose):
                await aclose()
        if self.generation_service is not None:
            await self.generation_service.aclose()

    def ensure_open(self) -> None:
        """Reinitialize closed default debugging repair provider across lifespans."""
        from backend.app.core.config import settings
        from backend.app.generation.provider import get_provider

        engine = getattr(self.controller, "repair_proposal_engine", None)
        provider = getattr(engine, "provider", None)
        if (
            engine is not None
            and getattr(engine, "_owns_default_provider", False)
            and getattr(provider, "_closed", False)
        ):
            engine.provider = get_provider(settings.effective_ai_provider)

    async def start_repair(
        self,
        request: RepairRequest,
        plan: ImplementationPlan | None = None,
        *,
        initial_report: VerificationReport | None = None,
        owner_actor_id: str | None = None,
        governance_store: Any | None = None,
    ) -> RepairResult:
        """Initiate bounded automated repair session for a failed execution."""
        repo_path = Path(request.repository_path).resolve()
        if not repo_path.exists() or not repo_path.is_dir():
            raise ValueError(f"Repository directory does not exist: {repo_path}")

        resolved_report = initial_report or self.execution_service.get_report(
            request.execution_id
        )
        if not resolved_report:
            raise ValueError(
                f"Execution report '{request.execution_id}' not found in "
                "execution service."
            )

        result = await self.controller.run_repair(
            request=request,
            initial_report=resolved_report,
            plan=plan,
        )

        self._repairs[result.repair_id] = result
        active_store = governance_store or self.governance_store
        if active_store is not None:
            active_store.record_resource_ownership(
                resource_type="repair",
                resource_id=result.repair_id,
                repository_ref=str(repo_path),
                owner_actor_id=owner_actor_id,
            )
        return result
