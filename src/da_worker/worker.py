"""Finalize a candidate answer after the generator/executor loop."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

from .contracts import AnswerAction, ReviewResult, RunRequest, RunResult, RunStatus
from .loop import GeneratorLoop, LoopResult, LoopStatus
from .protocols import Executor, Generator, Reviewer
from .reviewer import NoopReviewer, ReviewerError
from .skill_registry import SkillRegistry
from .workspace import PreparedWorkspace

RUN_METADATA_SCHEMA_VERSION = 1


class FinalizationError(RuntimeError):
    """Raised when final run artifacts cannot be written safely."""


class DataAnalysisWorker:
    """Run one attempt and finalize or reject its candidate answer."""

    def __init__(
        self,
        generator: Generator,
        executor: Executor,
        reviewer: Reviewer | None = None,
    ) -> None:
        """Construct the loop and bind the reviewer used for candidate answers."""

        self._loop = GeneratorLoop(generator, executor)
        self._reviewer = reviewer or NoopReviewer()
        if not callable(getattr(self._reviewer, "review", None)):
            raise ReviewerError("reviewer must provide review")

    def run(
        self,
        request: RunRequest,
        prepared: PreparedWorkspace,
        skills: SkillRegistry,
    ) -> RunResult:
        """Execute one loop attempt, review its answer, and persist run metadata."""

        if not isinstance(request, RunRequest):
            raise FinalizationError("request must be a RunRequest")
        if not isinstance(prepared, PreparedWorkspace):
            raise FinalizationError("prepared must be a PreparedWorkspace")
        if not isinstance(skills, SkillRegistry):
            raise FinalizationError("skills must be a SkillRegistry")

        workspace = _workspace_path(prepared)
        answer_path = _output_path(workspace, "answer.md")
        metadata_path = _output_path(workspace, "run.json")
        _clear_previous_outputs(answer_path, metadata_path)
        loop_result = self._loop.run(request, prepared, skills)

        result = self._finalize_result(
            request=request,
            workspace=workspace,
            answer_path=answer_path,
            loop_result=loop_result,
        )
        metadata = {
            "schema_version": RUN_METADATA_SCHEMA_VERSION,
            "result": result.to_dict(),
            "loop": loop_result.to_dict(),
        }
        try:
            _atomic_write_text(
                metadata_path,
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as exc:
            raise FinalizationError("could not write run.json") from exc
        return result

    def _finalize_result(
        self,
        *,
        request: RunRequest,
        workspace: Path,
        answer_path: Path,
        loop_result: LoopResult,
    ) -> RunResult:
        review: ReviewResult | None = None
        error = loop_result.error
        status = RunStatus.FAILED

        if loop_result.status is LoopStatus.ANSWER_READY:
            candidate = loop_result.answer
            if candidate is None:
                raise FinalizationError("answer-ready loop has no candidate")
            review, review_error = self._review_candidate(
                request=request,
                candidate=candidate,
                history=loop_result.history,
                workspace=workspace,
            )
            if review_error is not None:
                error = review_error
            elif review.accepted:
                try:
                    _atomic_write_text(answer_path, candidate.answer)
                except OSError as exc:
                    raise FinalizationError("could not write answer.md") from exc
                status = RunStatus.COMPLETED
                error = None
            else:
                error = (
                    f"reviewer rejected candidate answer: {review.feedback}"
                    if review.feedback
                    else "reviewer rejected candidate answer"
                )

        return RunResult(
            status=status,
            workspace=workspace,
            answer_path=answer_path if status is RunStatus.COMPLETED else None,
            action_count=loop_result.action_count,
            iteration=request.iteration,
            review=review,
            error=error,
        )

    def _review_candidate(
        self,
        *,
        request: RunRequest,
        candidate: AnswerAction,
        history: tuple[Mapping[str, Any], ...],
        workspace: Path,
    ) -> tuple[ReviewResult, str | None]:
        try:
            review = self._reviewer.review(
                question=request.question,
                answer=candidate,
                history=history,
                workspace=workspace,
            )
        except Exception as exc:
            review = ReviewResult(
                accepted=False,
                feedback=f"reviewer failed: {type(exc).__name__}",
            )
            return review, f"reviewer failed: {type(exc).__name__}"
        if not isinstance(review, ReviewResult):
            review = ReviewResult(
                accepted=False,
                feedback="reviewer returned an invalid result",
            )
            return review, "reviewer returned an invalid result"
        return review, None


def _workspace_path(prepared: PreparedWorkspace) -> Path:
    try:
        return prepared.workspace.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise FinalizationError("workspace does not exist") from exc


def _output_path(workspace: Path, name: str) -> Path:
    path = workspace / name
    if path.is_symlink():
        raise FinalizationError(f"{name} must not be a symlink")
    try:
        resolved = path.resolve(strict=False)
        resolved.relative_to(workspace)
    except (OSError, RuntimeError, ValueError) as exc:
        raise FinalizationError(f"{name} must remain inside the workspace") from exc
    return resolved


def _clear_previous_outputs(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise FinalizationError(
                f"could not clear previous output: {path.name}"
            ) from exc


def _atomic_write_text(path: Path, content: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
