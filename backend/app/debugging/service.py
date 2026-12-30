"""Debugging service providing API orchestration and session management."""

from pathlib import Path
from typing import Any

from backend.app.core.service_history import (
    list_through_durable_records,
    read_through_durable_record,
    resolve_service_history_store,
)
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
        db_path: str | Path | None = None,
    ) -> None:
        self.execution_service = execution_service or ExecutionService()
        self.generation_service = generation_service
        self.governance_store = governance_store
        self._default_db_path = db_path
        self.controller = controller or BoundedRepairController(
            execution_service=self.execution_service
        )
        self._repairs: dict[str, RepairResult] = {}
        self._persisted_ids: set[str] = set()
        self._deleted_ids: set[str] = set()

    def _resolve_store(self, governance_store: Any | None = None) -> Any | None:
        """Resolve explicit, configured, or environment-default SQLite store."""
        active, updated = resolve_service_history_store(
            explicit_store=governance_store,
            configured_store=self.governance_store,
            db_path=self._default_db_path,
        )
        self.governance_store = updated
        return active

    def get_repair(
        self,
        repair_id: str,
        *,
        governance_store: Any | None = None,
    ) -> RepairResult | None:
        """Retrieve stored repair result authoritatively."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(active_store, "get_repair_result"):
            return read_through_durable_record(
                repair_id,
                cache=self._repairs,
                persisted_ids=self._persisted_ids,
                deleted_ids=self._deleted_ids,
                db_getter=active_store.get_repair_result,
            )
        return self._repairs.get(repair_id)

    def get_repair_repository(
        self,
        repair_id: str,
        *,
        governance_store: Any | None = None,
    ) -> str | None:
        """Return repository path for a repair run, consulting persistent store."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(active_store, "get_resource_ownership"):
            owned = active_store.get_resource_ownership("repair", repair_id)
            if owned is not None:
                return str(owned[0])
        repair = self.get_repair(repair_id, governance_store=active_store)
        if repair is not None:
            return repair.repository_path
        return None

    def list_repairs(
        self,
        *,
        repository_id: str | None = None,
        governance_store: Any | None = None,
    ) -> list[RepairResult]:
        """List stored repair run results authoritatively."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(active_store, "list_repair_results"):
            return list_through_durable_records(
                cache=self._repairs,
                persisted_ids=self._persisted_ids,
                deleted_ids=self._deleted_ids,
                db_lister=lambda: active_store.list_repair_results(
                    repository_id=repository_id
                ),
                key_fn=lambda item: item.repair_id,
                mem_filter_fn=(
                    None
                    if repository_id is None
                    else (lambda item: item.repository_path == repository_id)
                ),
                evict_stale=repository_id is None,
            )
        items = list(self._repairs.values())
        if repository_id is not None:
            return [r for r in items if r.repository_path == repository_id]
        return items

    def get_repair_history(
        self,
        repair_id: str,
        *,
        governance_store: Any | None = None,
    ) -> list[RepairAttempt] | None:
        """Retrieve attempt history for a repair run authoritatively."""
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(active_store, "get_repair_attempts"):
            attempts: list[RepairAttempt] | None = active_store.get_repair_attempts(
                repair_id
            )
            if attempts is not None:
                return attempts
        repair = self.get_repair(repair_id, governance_store=active_store)
        if not repair:
            return None
        return repair.attempts

    def delete_repair(
        self,
        repair_id: str,
        *,
        governance_store: Any | None = None,
    ) -> bool:
        """Delete a stored repair session record."""
        existed_in_mem = repair_id in self._repairs
        self._repairs.pop(repair_id, None)
        self._persisted_ids.discard(repair_id)
        self._deleted_ids.add(repair_id)
        active_store = self._resolve_store(governance_store)
        if active_store is not None and hasattr(active_store, "delete_repair_result"):
            return bool(active_store.delete_repair_result(repair_id))
        return existed_in_mem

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
        expected_version: int | None = None,
    ) -> RepairResult:
        """Initiate bounded automated repair session for a failed execution."""
        repo_path = Path(request.repository_path).resolve()
        if not repo_path.exists() or not repo_path.is_dir():
            raise ValueError(f"Repository directory does not exist: {repo_path}")

        active_store = self._resolve_store(governance_store)
        resolved_report = initial_report or self.execution_service.get_report(
            request.execution_id,
            governance_store=active_store,
        )
        if (
            not resolved_report
            and active_store is not None
            and hasattr(active_store, "get_verification_report")
        ):
            resolved_report = active_store.get_verification_report(request.execution_id)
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
        if active_store is not None:
            if hasattr(active_store, "save_repair_result"):
                active_store.save_repair_result(
                    result,
                    repository_id=str(repo_path),
                    owner_actor_id=owner_actor_id,
                    expected_version=expected_version,
                )
                self._persisted_ids.add(result.repair_id)
                self._deleted_ids.discard(result.repair_id)
            elif hasattr(active_store, "record_resource_ownership"):
                active_store.record_resource_ownership(
                    resource_type="repair",
                    resource_id=result.repair_id,
                    repository_ref=str(repo_path),
                    owner_actor_id=owner_actor_id,
                )
        return result
