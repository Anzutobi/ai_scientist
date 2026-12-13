"""Run da-worker tasks through a Supervisor analysis gateway."""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
import hashlib
import json
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping

import da_worker
from da_worker.prompting import build_generator_messages

from ..contracts.loader import now_iso, sha256_file, validate_artifact, write_json_atomic
from .models import AnalysisTaskSpec
from .research_result_adapter import ResearchResultError, verified_prediction_jsonl


class DataAnalysisError(RuntimeError):
    """Raised when an analysis task cannot be prepared or gate-approved."""


class DataAnalysisComponentError(DataAnalysisError):
    """分析组件本身没有完成工作（执行器失败、调用异常或产物不可解析）。

    与"分析成功但裁决数据不合格"区分：前者是可恢复的组件问题，调用方应保留
    检查点后重试或暂停，不能把它写成数据质量结论。
    """


class SupervisorToolGatewayExecutor:
    """Translate da-worker actions into Supervisor-approved tool executions."""

    def __init__(self, gateway: Any) -> None:
        if not callable(getattr(gateway, "execute_analysis_action", None)):
            raise DataAnalysisError("Supervisor gateway must provide execute_analysis_action")
        self.gateway = gateway

    def execute(self, action: Any, *, workspace: Path) -> da_worker.ExecutionResult:
        response = self.gateway.execute_analysis_action(action.to_dict(), workspace=workspace)
        if not isinstance(response, Mapping):
            raise DataAnalysisError("Supervisor gateway returned an invalid analysis result")
        artifact_dir = Path(response.get("artifact_dir", workspace / "executions"))
        result = da_worker.ExecutionResult(
            ok=response.get("ok") is True,
            exit_code=response.get("exit_code"),
            stdout=response.get("stdout", "") if isinstance(response.get("stdout", ""), str) else "",
            stderr=response.get("stderr", "") if isinstance(response.get("stderr", ""), str) else "",
            timed_out=response.get("timed_out") is True,
            artifact_dir=artifact_dir,
        )
        return result


class ResearchAnalysisGenerator:
    """Use the configured ResearchChat model while retaining da-worker prompts and actions."""

    def __init__(self, chat: Callable[..., Any]) -> None:
        if not callable(chat):
            raise DataAnalysisError("analysis chat callback must be callable")
        self.chat = chat

    def next_action(self, *, request, prepared, skills, history):
        messages = build_generator_messages(request, prepared, skills, history)
        response = self.chat(messages, timeout=request.timeout_seconds)
        try:
            return da_worker.parse_action(response)
        except da_worker.ContractError as error:
            raw = json.dumps(response, ensure_ascii=False, default=str)
            raise da_worker.ActionFormatError(str(error), raw) from error


class DataAnalysisService:
    """Prepare, run, and gate one data audit or exploratory analysis task."""

    def __init__(
        self,
        gateway_factory: Callable[..., Any],
        generator: Any | None = None,
        reviewer: Any | None = None,
        skills_directory: Path | None = None,
    ) -> None:
        if not callable(gateway_factory):
            raise DataAnalysisError("gateway_factory must create a task-scoped Supervisor gateway")
        self.gateway_factory = gateway_factory
        self.generator = generator
        self.reviewer = reviewer
        self.skills_directory = skills_directory or Path(da_worker.__file__).resolve().parent / "skills"

    def run(
        self,
        task: AnalysisTaskSpec,
        *,
        dataset_path: Path,
        experiment_directory: Path,
        verified_run: Mapping[str, Any] | None = None,
        protocol_record: Mapping[str, Any] | None = None,
    ) -> dict:
        """Run under ``experiment_directory/analysis/<type>/<task_id>`` and submit outputs to the Gate."""
        if not isinstance(task, AnalysisTaskSpec):
            raise DataAnalysisError("task must be an AnalysisTaskSpec")
        verified_payload = _mapping(verified_run) if verified_run is not None else None
        if verified_run is not None and verified_payload is None:
            raise DataAnalysisError("verified_run must be a Supervisor-verified result object")
        dataset = Path(dataset_path)
        try:
            if dataset.is_symlink() or not dataset.exists() or not (dataset.is_file() or dataset.is_dir()):
                raise DataAnalysisError("analysis dataset must be an existing regular file or directory")
            dataset = dataset.resolve(strict=True)
        except OSError as exc:
            raise DataAnalysisError("could not resolve the analysis dataset") from exc
        source_dataset_sha = _dataset_hash(dataset)
        if task.analysis_type in {"dataset_audit", "exploratory"}:
            if not isinstance(protocol_record, Mapping) or protocol_record.get("verdict") != "APPROVED":
                raise DataAnalysisError("dataset_audit and exploratory analysis require ProtocolManagement approval")
            if protocol_record.get("draft") != {"task": task.to_dict(), "dataset_sha256": source_dataset_sha}:
                raise DataAnalysisError("analysis protocol approval does not match this task and dataset")
        if task.analysis_type == "error_diagnostic" and (
            verified_payload is None or verified_payload.get("verification_status") != "VERIFIED"
        ):
            raise DataAnalysisError("error_diagnostic requires a Supervisor-verified research result")
        verified_dataset_contents = None
        if task.analysis_type == "error_diagnostic":
            try:
                verified_dataset_contents = verified_prediction_jsonl(verified_payload.get("candidate_samples", []))
            except (KeyError, TypeError, ValueError, ResearchResultError) as error:
                raise DataAnalysisError("error_diagnostic requires verified sample predictions and targets") from error

        run_directory = Path(experiment_directory).resolve()
        output_directory = run_directory / "analysis" / task.analysis_type / task.task_id
        if output_directory.exists():
            raise DataAnalysisError("analysis task output already exists")
        verified_dataset_temp = None
        if verified_dataset_contents is not None:
            verified_dataset_temp = tempfile.TemporaryDirectory(prefix="scientist-verified-analysis-")
            dataset = Path(verified_dataset_temp.name) / "verified_predictions.jsonl"
            dataset.write_bytes(verified_dataset_contents)
        try:
            request = da_worker.RunRequest(
                question=_question(task, dataset.name),
                dataset=dataset,
                workspace=output_directory,
                skills_dir=self.skills_directory,
                iteration=int(task.parameters.get("iteration", 1)),
                max_actions=int(task.parameters.get("max_actions", 8)),
                timeout_seconds=float(task.parameters.get("timeout_seconds", 60.0)),
            )
            prepared = da_worker.prepare_workspace(request)
        finally:
            if verified_dataset_temp is not None:
                verified_dataset_temp.cleanup()
        skills = da_worker.discover_skills(self.skills_directory)
        write_json_atomic(output_directory / "analysis_task.json", task.to_dict())
        gateway = self.gateway_factory(
            task_spec=task.to_dict(),
            workspace=output_directory,
            dataset_path=prepared.dataset_path,
            experiment_directory=run_directory,
            verified_run=verified_payload,
            protocol_record=dict(protocol_record) if protocol_record is not None else None,
            skills_directory=self.skills_directory,
        )
        worker = da_worker.DataAnalysisWorker(
            generator=self.generator or _default_generator(),
            executor=SupervisorToolGatewayExecutor(gateway),
            reviewer=self.reviewer,
        )
        result = worker.run(request, prepared, skills)
        if result.status is not da_worker.RunStatus.COMPLETED or result.answer_path is None:
            raise DataAnalysisError(result.error or "da-worker did not complete the analysis")

        source_sha = (str(verified_payload["source_sha256"]) if verified_payload is not None
                      else source_dataset_sha)
        output_files = _analysis_files(output_directory)
        record = {
            "schema_version": 1,
            "task_id": task.task_id,
            "research_id": task.research_id,
            "hypothesis_id": task.hypothesis_id,
            "experiment_run_id": task.parameters.get("experiment_run_id"),
            "analysis_type": task.analysis_type,
            "status": "COMPLETED",
            "verification_status": "VERIFIED" if verified_run is not None else "NOT_REQUIRED",
            "source_sha256": source_sha,
            "output_files": output_files,
            "generated_at": now_iso(),
            "limitations": [],
        }
        if verified_payload is not None:
            record["source_manifest_sha256"] = verified_payload["manifest_sha256"]
            record["source_result_sha256"] = verified_payload["result_sha256"]
            record["experiment_protocol_sha256"] = verified_payload["protocol_sha256"]
        validate_artifact("analysis_record", record)
        write_json_atomic(output_directory / "analysis_record.json", record)
        receipt = gateway.validate_analysis_artifacts(record, output_directory)
        if not isinstance(receipt, Mapping) or receipt.get("artifact_state") != "APPROVED":
            raise DataAnalysisError("Supervisor ArtifactGate did not approve analysis outputs")
        return {"record": record, "receipt": dict(receipt), "answer_path": str(result.answer_path)}


def _question(task: AnalysisTaskSpec, dataset_name: str) -> str:
    supplied = task.parameters.get("question")
    if isinstance(supplied, str) and supplied.strip():
        question = supplied.strip()
    elif task.analysis_type == "dataset_audit":
        question = f"Audit the data quality and structure of data/{dataset_name}."
    elif task.analysis_type == "error_diagnostic":
        question = f"Provide supplementary exploratory diagnostics for verified run {task.parameters['experiment_run_id']}."
    else:
        question = f"Explore the data in data/{dataset_name} and answer the research question."
    return (question + " The frozen dataset is under data/. Save tables and figures under output/. "
            "Files from completed actions are readable under previous_output/. "
            "Keep raw sample rows out of the answer and tool logs. Summarize findings with their denominators and caveats.")


def _default_generator() -> Any:
    config = da_worker.DeepSeekConfig.from_env()
    return da_worker.DeepSeekGenerator(da_worker.DeepSeekFlashClient(config))


def _dataset_hash(path: Path) -> str:
    if path.is_file():
        return sha256_file(path)
    entries = []
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            raise DataAnalysisError("analysis dataset directory must not contain symlinks")
        if item.is_file():
            entries.append((item.relative_to(path).as_posix(), sha256_file(item)))
    payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _analysis_files(workspace: Path) -> dict[str, str]:
    files = {}
    for path in sorted(workspace.rglob("*")):
        relative = path.relative_to(workspace).as_posix()
        if path.is_symlink():
            raise DataAnalysisError(f"analysis output must not contain symlinks: {relative}")
        if not path.is_file() or relative.startswith(("data/", "supervisor/")):
            continue
        files[relative] = sha256_file(path)
    return files


def _mapping(value: Any) -> dict | None:
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value):
        return asdict(value)
    return None
