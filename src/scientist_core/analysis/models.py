"""Analysis task contracts shared by the analysis services."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal

from ..contracts.loader import validate_artifact

AnalysisType = Literal["dataset_audit", "error_diagnostic", "exploratory"]


@dataclass(frozen=True)
class AnalysisTaskSpec:
    """A bounded analysis request attached to one research run."""

    task_id: str
    research_id: str
    analysis_type: AnalysisType
    parameters: dict[str, Any]
    hypothesis_id: str | None = None
    dataset_ref: str | None = None

    def __post_init__(self) -> None:
        """Reject malformed task identities and task-specific missing inputs."""
        if not isinstance(self.task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,127}", self.task_id):
            raise ValueError("task_id must be a stable path-safe identifier")
        if not isinstance(self.research_id, str) or len(self.research_id.strip()) < 8:
            raise ValueError("research_id must contain at least eight characters")
        if not isinstance(self.analysis_type, str) or self.analysis_type not in {
            "dataset_audit", "error_diagnostic", "exploratory"
        }:
            raise ValueError("unsupported analysis_type")
        if not isinstance(self.parameters, dict):
            raise ValueError("parameters must be an object")
        if self.hypothesis_id is not None and (
            not isinstance(self.hypothesis_id, str)
            or not re.fullmatch(r"H[1-9][0-9]*(?:-R[1-9][0-9]*)*", self.hypothesis_id)
        ):
            raise ValueError("hypothesis_id must use the registered H-number format")
        if self.analysis_type in {"dataset_audit", "exploratory"} and not self.dataset_ref:
            raise ValueError(f"{self.analysis_type} requires dataset_ref")
        if self.analysis_type == "error_diagnostic" and not self.parameters.get("experiment_run_id"):
            raise ValueError("error_diagnostic requires parameters.experiment_run_id")
        validate_artifact("analysis_task", self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        """Return the schema-shaped task object stored with analysis artifacts."""
        return {
            "task_id": self.task_id,
            "research_id": self.research_id,
            "hypothesis_id": self.hypothesis_id,
            "analysis_type": self.analysis_type,
            "parameters": dict(self.parameters),
            "dataset_ref": self.dataset_ref,
        }
