"""Validated execution context and artifact reference tracking for workflows."""

import importlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_serializer, field_validator

from backend.app.orchestration.models import WorkflowConfiguration
from backend.app.orchestration.states import StageType

_SHARED_DATA_SCHEMA_VERSION = 1

# Closed allowlist mapping canonical model tags to (module_path, class_name).
# Never resolve arbitrary module/class names from persisted payloads.
_SHARED_DATA_MODEL_TYPES: dict[str, tuple[str, str]] = {
    "RepositoryInfo": ("backend.app.repository.models", "RepositoryInfo"),
    "IssueContext": ("backend.app.issue.models", "IssueContext"),
    "ImplementationPlan": ("backend.app.planning.models", "ImplementationPlan"),
    "GenerationResult": ("backend.app.generation.models", "GenerationResult"),
    "VerificationReport": ("backend.app.execution.models", "VerificationReport"),
    "RepairResult": ("backend.app.debugging.models", "RepairResult"),
    "ReviewReport": ("backend.app.review.models", "ReviewReport"),
}

# Backward-compatible un-enveloped keys from pre-5.14.2 persisted JSON.
_LEGACY_SHARED_DATA_KEY_TYPES: dict[str, str] = {
    "repository_info": "RepositoryInfo",
    "issue_context": "IssueContext",
    "implementation_plan": "ImplementationPlan",
    "generation_result": "GenerationResult",
    "verification_report": "VerificationReport",
    "repair_result": "RepairResult",
    "review_report": "ReviewReport",
}


def _resolve_shared_model_class(type_tag: str) -> type[BaseModel]:
    """Resolve an explicitly allowlisted shared_data Pydantic model class."""
    target = _SHARED_DATA_MODEL_TYPES.get(type_tag)
    if target is None:
        raise ValueError(f"Unsupported shared_data model type '{type_tag}'")
    module_path, class_name = target
    module = importlib.import_module(module_path)
    model_cls = getattr(module, class_name)
    if not isinstance(model_cls, type) or not issubclass(model_cls, BaseModel):
        raise ValueError(f"Allowlisted type '{type_tag}' is not a Pydantic model")
    return model_cls


def _hydrate_shared_data_entry(key: str, value: Any) -> Any:
    """Validate and rehydrate typed models or JSON-safe entries in shared_data."""
    if isinstance(value, BaseModel):
        type_tag = type(value).__name__
        expected_cls = _SHARED_DATA_MODEL_TYPES.get(type_tag)
        if expected_cls is None or not isinstance(
            value, _resolve_shared_model_class(type_tag)
        ):
            raise ValueError(
                f"Unsupported Pydantic model '{type_tag}' for shared_data['{key}']"
            )
        return value

    if isinstance(value, dict) and ("__af_type__" in value or "__af_schema__" in value):
        allowed_keys = {"__af_type__", "__af_schema__", "data"}
        extra_keys = set(value.keys()) - allowed_keys
        if extra_keys:
            raise ValueError(
                f"Unexpected envelope keys {sorted(extra_keys)} in shared_data['{key}']"
            )
        raw_type_tag = value.get("__af_type__")
        schema_ver = value.get("__af_schema__")
        payload = value.get("data")
        if (
            not isinstance(raw_type_tag, str)
            or raw_type_tag not in _SHARED_DATA_MODEL_TYPES
        ):
            raise ValueError(
                f"Unsupported or unknown __af_type__ '{raw_type_tag}' "
                f"in shared_data['{key}']"
            )
        type_tag = raw_type_tag
        if schema_ver != _SHARED_DATA_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported __af_schema__ '{schema_ver}' for '{type_tag}' in "
                f"shared_data['{key}']"
            )
        if not isinstance(payload, dict):
            raise ValueError(
                f"Malformed typed envelope payload in shared_data['{key}']"
            )
        model_cls = _resolve_shared_model_class(type_tag)
        return model_cls.model_validate(payload)

    if isinstance(value, dict) and key in _LEGACY_SHARED_DATA_KEY_TYPES:
        model_cls = _resolve_shared_model_class(_LEGACY_SHARED_DATA_KEY_TYPES[key])
        return model_cls.model_validate(value)

    return value


def _serialize_shared_data_entry(value: Any) -> Any:
    """Serialize allowlisted Pydantic models into versioned typed envelopes."""
    if isinstance(value, BaseModel):
        type_tag = type(value).__name__
        if type_tag not in _SHARED_DATA_MODEL_TYPES:
            raise ValueError(f"Unsupported shared_data model type '{type_tag}'")
        return {
            "__af_type__": type_tag,
            "__af_schema__": _SHARED_DATA_SCHEMA_VERSION,
            "data": value.model_dump(mode="json"),
        }
    return value


class WorkflowArtifactReferences(BaseModel):
    """Structured references to artifacts created across workflow stages."""

    repository_analysis_id: str | None = Field(
        default=None,
        description="Repository intelligence analysis identifier",
    )
    repository_analysis_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of repository context",
    )
    issue_analysis_id: str | None = Field(
        default=None,
        description="Issue intelligence analysis identifier",
    )
    issue_analysis_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of analyzed issue requirements",
    )
    implementation_plan_id: str | None = Field(
        default=None,
        description="Implementation planning task plan identifier",
    )
    implementation_plan_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of task plan",
    )
    generation_id: str | None = Field(
        default=None,
        description="Code generation output identifier",
    )
    generation_patch_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of initial generated patch",
    )
    execution_id: str | None = Field(
        default=None,
        description="Execution sandbox verification report identifier",
    )
    execution_verification_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of verification report",
    )
    repair_id: str | None = Field(
        default=None,
        description="Automatic repair session identifier",
    )
    repair_patch_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of repaired patch",
    )
    review_id: str | None = Field(
        default=None,
        description="Code review report identifier",
    )
    review_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of review report",
    )
    approval_id: str | None = Field(
        default=None,
        description="Human approval request identifier",
    )
    approval_hash: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of approval record",
    )
    active_artifact_id: str | None = Field(
        default=None,
        description="Server-side vault artifact ID for active candidate patch",
    )
    active_artifact_version: int = Field(
        default=1,
        description="Version of active server-side vault artifact",
    )
    active_evidence_digest: str | None = Field(
        default=None,
        description="SHA-256 digest of active vault artifact evidence",
    )
    release_id: str | None = Field(
        default=None,
        description="Controlled release execution identifier",
    )
    release_pr_number: int | None = Field(
        default=None,
        description="Pull request number created during release",
    )
    release_pr_url: str | None = Field(
        default=None,
        description="Pull request HTML URL",
    )


class WorkflowContext(BaseModel):
    """Validated in-flight context maintaining artifact links and history."""

    workflow_id: str = Field(
        description="Unique workflow run identifier",
    )
    repository_id: str = Field(
        description="Target repository reference or path",
    )
    repository_path: Path | None = Field(
        default=None,
        description="Optional local filesystem path to repository",
    )
    issue_reference: str = Field(
        description="Target issue identifier, URL, or problem statement",
    )
    target_branch: str = Field(
        default="main",
        description="Target base branch for release candidate pull request",
    )
    configuration: WorkflowConfiguration = Field(
        default_factory=WorkflowConfiguration,
        description="Workflow configuration options and limits",
    )
    artifacts: WorkflowArtifactReferences = Field(
        default_factory=WorkflowArtifactReferences,
        description="References to produced stage artifacts",
    )
    current_stage: StageType | None = Field(
        default=None,
        description="Currently executing stage type",
    )
    stage_outputs: dict[str, Any] = Field(
        default_factory=dict,
        description="Lightweight output summaries keyed by stage name",
    )
    execution_history: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Chronological log of stage execution events",
    )
    shared_data: dict[str, Any] = Field(
        default_factory=dict,
        description="Typed models and metadata shared between stage adapters",
    )

    @field_validator("shared_data", mode="before")
    @classmethod
    def _validate_and_hydrate_shared_data(cls, value: Any) -> dict[str, Any]:
        """Validate and rehydrate typed model entries inside shared_data."""
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("shared_data must be a mapping.")
        hydrated: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("shared_data keys must be strings.")
            hydrated[key] = _hydrate_shared_data_entry(key, item)
        return hydrated

    @field_serializer("shared_data", when_used="json")
    def _serialize_shared_data_for_json(self, value: dict[str, Any]) -> dict[str, Any]:
        """Serialize typed models inside shared_data with versioned envelopes."""
        return {key: _serialize_shared_data_entry(item) for key, item in value.items()}

    def record_stage_output(self, stage: StageType, output: dict[str, Any]) -> None:
        """Store lightweight output metadata for a stage."""
        self.stage_outputs[stage.value] = output
        self.execution_history.append(
            {
                "stage": stage.value,
                "timestamp": datetime.now(UTC).isoformat(),
                "output_keys": list(output.keys()),
            }
        )

    def get_stage_output(self, stage: StageType) -> dict[str, Any] | None:
        """Retrieve output metadata for a previously completed stage."""
        return self.stage_outputs.get(stage.value)

    def get_effective_patch_hash(self) -> str | None:
        """Return repair patch hash if repaired, else generation patch hash."""
        return self.artifacts.repair_patch_hash or self.artifacts.generation_patch_hash

    def has_artifact(self, artifact_name: str) -> bool:
        """Check if an artifact reference field is populated."""
        return getattr(self.artifacts, artifact_name, None) is not None
