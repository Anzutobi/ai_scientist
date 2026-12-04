"""Reviewer boundary and finalization tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest.mock import patch

import da_worker
from da_worker import (
    AnswerAction,
    DataAnalysisWorker,
    DeepSeekGenerator,
    DispatchingExecutor,
    FinalizationError,
    LLMResponse,
    LoopStatus,
    PythonExecutor,
    ReviewResult,
    RunRequest,
    RunStatus,
    SkillExecutor,
    discover_skills,
    prepare_workspace,
)


class FakeLLM:
    def __init__(self, responses: Sequence[LLMResponse | Exception]):
        self.responses = list(responses)
        self.calls = []

    def complete_json(
        self, messages: Sequence[Mapping[str, str]]
    ) -> LLMResponse:
        self.calls.append(tuple(dict(message) for message in messages))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def model_response(data: Mapping[str, Any]) -> LLMResponse:
    return LLMResponse(
        data=dict(data),
        content=json.dumps(data),
        model="deepseek-flash",
        finish_reason="stop",
    )


def answer_response(answer: str) -> LLMResponse:
    return model_response(
        {"plan": "Finish.", "action": "answer", "answer": answer}
    )


class SpyReviewer:
    def __init__(self, result: ReviewResult):
        self.result = result
        self.context: dict[str, Any] = {}

    def review(
        self,
        *,
        question: str,
        answer: AnswerAction,
        history: Sequence[Mapping[str, Any]],
        workspace: Path,
    ) -> ReviewResult:
        self.context = {
            "question": question,
            "answer": answer,
            "history": tuple(history),
            "workspace": workspace,
        }
        return self.result


class RaisingReviewer:
    def review(self, **kwargs: Any) -> ReviewResult:
        raise RuntimeError("api_key=should-not-leak")


class InvalidReviewer:
    def review(self, **kwargs: Any) -> Any:
        return "accepted"


class DataAnalysisWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        source = root / "input.csv"
        source.write_text("value\n1\n", encoding="utf-8")
        self.request = RunRequest(
            question="What is the value?",
            dataset=source,
            workspace=root / "workspace",
        )
        self.prepared = prepare_workspace(self.request)
        skills_dir = Path(da_worker.__file__).resolve().parent / "skills"
        self.skills = discover_skills(skills_dir)
        self.executor = DispatchingExecutor(
            PythonExecutor(),
            SkillExecutor(self.skills),
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _worker(self, llm: FakeLLM, reviewer=None) -> DataAnalysisWorker:
        return DataAnalysisWorker(
            DeepSeekGenerator(llm),
            self.executor,
            reviewer,
        )

    def test_default_noop_reviewer_accepts_and_writes_artifacts(self) -> None:
        llm = FakeLLM([answer_response("# Final answer")])

        result = self._worker(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertTrue(result.review.accepted)
        self.assertEqual(
            result.answer_path.read_text(encoding="utf-8"), "# Final answer"
        )
        metadata = json.loads(
            (self.prepared.workspace / "run.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(metadata["schema_version"], 1)
        self.assertEqual(metadata["result"]["status"], "completed")
        self.assertEqual(
            metadata["loop"]["status"], LoopStatus.ANSWER_READY.value
        )
        self.assertEqual(
            metadata["loop"]["answer"]["answer"], "# Final answer"
        )

    def test_reviewer_receives_candidate_history_and_workspace(self) -> None:
        llm = FakeLLM(
            [
                model_response(
                    {
                        "plan": "Create a file.",
                        "action": "run_python",
                        "code": "print('observed')",
                    }
                ),
                answer_response("Reviewed"),
            ]
        )
        reviewer = SpyReviewer(ReviewResult(accepted=True))

        result = self._worker(llm, reviewer).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(reviewer.context["question"], self.request.question)
        self.assertIsInstance(reviewer.context["answer"], AnswerAction)
        self.assertEqual(len(reviewer.context["history"]), 2)
        self.assertEqual(
            reviewer.context["workspace"], self.prepared.workspace
        )

    def test_rejected_candidate_is_failed_and_preserved_in_metadata(self) -> None:
        llm = FakeLLM([answer_response("Needs work")])
        reviewer = SpyReviewer(
            ReviewResult(accepted=False, feedback="Missing evidence")
        )

        result = self._worker(llm, reviewer).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIsNone(result.answer_path)
        self.assertEqual(result.review.feedback, "Missing evidence")
        self.assertFalse((self.prepared.workspace / "answer.md").exists())
        metadata = json.loads(
            (self.prepared.workspace / "run.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(metadata["result"]["status"], "failed")
        self.assertEqual(
            metadata["loop"]["answer"]["answer"], "Needs work"
        )

    def test_rejected_run_removes_stale_answer(self) -> None:
        answer_path = self.prepared.workspace / "answer.md"
        answer_path.write_text("stale", encoding="utf-8")
        llm = FakeLLM([answer_response("Needs work")])
        reviewer = SpyReviewer(
            ReviewResult(accepted=False, feedback="Stale candidate")
        )

        result = self._worker(llm, reviewer).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertFalse(answer_path.exists())

    def test_loop_failure_skips_reviewer(self) -> None:
        llm = FakeLLM(
            [
                model_response(
                    {
                        "plan": "Run forever.",
                        "action": "run_python",
                        "code": "print('action')",
                    }
                )
            ]
        )
        request = RunRequest(
            question=self.request.question,
            dataset=self.request.dataset,
            workspace=self.request.workspace,
            max_actions=1,
        )
        reviewer = SpyReviewer(ReviewResult(accepted=True))

        result = self._worker(llm, reviewer).run(
            request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIsNone(result.review)
        self.assertEqual(reviewer.context, {})
        self.assertTrue((self.prepared.workspace / "run.json").is_file())

    def test_reviewer_exception_is_credential_safe_failure(self) -> None:
        llm = FakeLLM([answer_response("Candidate")])

        result = self._worker(llm, RaisingReviewer()).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertFalse(result.review.accepted)
        self.assertNotIn("should-not-leak", result.error)
        self.assertIn("RuntimeError", result.error)
        self.assertFalse((self.prepared.workspace / "answer.md").exists())

    def test_invalid_reviewer_result_is_failure(self) -> None:
        llm = FakeLLM([answer_response("Candidate")])

        result = self._worker(llm, InvalidReviewer()).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIn("invalid result", result.error)

    def test_answer_write_failure_raises_finalization_error(self) -> None:
        llm = FakeLLM([answer_response("Candidate")])

        with patch(
            "da_worker.worker._atomic_write_text",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaisesRegex(FinalizationError, "answer.md"):
                self._worker(llm).run(
                    self.request, self.prepared, self.skills
                )

    def test_symlinked_answer_path_is_rejected(self) -> None:
        llm = FakeLLM([answer_response("Candidate")])
        outside = Path(self.temp.name) / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        answer_path = self.prepared.workspace / "answer.md"
        try:
            answer_path.symlink_to(outside)
        except OSError:
            self.skipTest("symlink creation is not permitted")

        with self.assertRaisesRegex(FinalizationError, "symlink"):
            self._worker(llm).run(
                self.request, self.prepared, self.skills
            )


if __name__ == "__main__":
    unittest.main()
