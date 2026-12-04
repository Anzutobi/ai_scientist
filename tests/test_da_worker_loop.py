"""Generator/executor loop tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

import da_worker
from da_worker import (
    ActionFormatError,
    AnswerAction,
    DeepSeekGenerator,
    DispatchingExecutor,
    GeneratorLoop,
    LLMError,
    LLMResponse,
    LoopStatus,
    PythonExecutor,
    RunPythonAction,
    RunRequest,
    RunSkillAction,
    SkillExecutor,
    discover_skills,
    prepare_workspace,
)


class FakeLLM:
    def __init__(self, responses: Sequence[LLMResponse | Exception]):
        self.responses = list(responses)
        self.calls: list[Sequence[Mapping[str, str]]] = []

    def complete_json(
        self, messages: Sequence[Mapping[str, str]]
    ) -> LLMResponse:
        self.calls.append(tuple(dict(message) for message in messages))
        if not self.responses:
            raise AssertionError("fake LLM ran out of responses")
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


def answer(message: str) -> LLMResponse:
    return model_response(
        {"plan": "Report the result.", "action": "answer", "answer": message}
    )


class GeneratorLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        source = root / "input.csv"
        source.write_text("name,value\na,1\nb,2\n", encoding="utf-8")
        self.request = RunRequest(
            question="What is in the dataset?",
            dataset=source,
            workspace=root / "workspace",
            max_actions=8,
        )
        self.prepared = prepare_workspace(self.request)
        skills_dir = Path(da_worker.__file__).resolve().parent / "skills"
        self.skills = discover_skills(skills_dir)
        self.dispatcher = DispatchingExecutor(
            PythonExecutor(),
            SkillExecutor(self.skills),
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _loop(self, llm: FakeLLM) -> GeneratorLoop:
        return GeneratorLoop(DeepSeekGenerator(llm), self.dispatcher)

    def test_deepseek_generator_builds_prompt_and_parses_action(self) -> None:
        llm = FakeLLM([answer("done")])
        generator = DeepSeekGenerator(llm)

        action = generator.next_action(
            request=self.request,
            prepared=self.prepared,
            skills=self.skills,
            history=(),
        )

        self.assertIsInstance(action, AnswerAction)
        self.assertEqual(len(llm.calls), 1)
        self.assertIn("What is in the dataset?", llm.calls[0][1]["content"])
        self.assertIn("summarize_csv", llm.calls[0][0]["content"])

    def test_code_then_answer_completes_candidate_loop(self) -> None:
        llm = FakeLLM(
            [
                model_response(
                    {
                        "plan": "Write a result.",
                        "action": "run_python",
                        "code": (
                            "from pathlib import Path\n"
                            "Path('result.txt').write_text('observed')\n"
                            "print('code complete')\n"
                        ),
                    }
                ),
                answer("# Candidate answer"),
            ]
        )

        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, LoopStatus.ANSWER_READY)
        self.assertEqual(result.action_count, 2)
        self.assertEqual(result.answer.answer, "# Candidate answer")
        self.assertEqual(
            (self.prepared.workspace / "result.txt").read_text(
                encoding="utf-8"
            ),
            "observed",
        )
        self.assertFalse((self.prepared.workspace / "answer.md").exists())
        self.assertEqual([item["kind"] for item in result.history], [
            "execution",
            "answer",
        ])
        lines = self.prepared.history_path.read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["kind"], "answer")

    def test_execution_failure_is_feedback_for_next_model_call(self) -> None:
        llm = FakeLLM(
            [
                model_response(
                    {
                        "plan": "Fail visibly.",
                        "action": "run_python",
                        "code": (
                            "import sys\n"
                            "print('failure output', file=sys.stderr)\n"
                            "raise SystemExit(5)\n"
                        ),
                    }
                ),
                answer("Recovered"),
            ]
        )

        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, LoopStatus.ANSWER_READY)
        self.assertEqual(
            result.history[0]["result"]["exit_code"], 5
        )
        self.assertIn("failure output", llm.calls[1][1]["content"])

    def test_skill_action_is_dispatched_and_observed(self) -> None:
        llm = FakeLLM(
            [
                model_response(
                    {
                        "plan": "Summarize the CSV.",
                        "action": "run_skill",
                        "tool": "summarize_csv",
                        "arguments": {"path": "data/input.csv"},
                    }
                ),
                answer("The dataset has two rows."),
            ]
        )

        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, LoopStatus.ANSWER_READY)
        execution = result.history[0]
        self.assertEqual(execution["kind"], "execution")
        output = json.loads(execution["result"]["stdout"])
        self.assertEqual(output["row_count"], 2)
        self.assertIn("row_count", llm.calls[1][1]["content"])

    def test_malformed_action_is_recorded_and_recovered(self) -> None:
        llm = FakeLLM(
            [
                model_response(
                    {
                        "plan": "Invalid",
                        "action": "not_supported",
                    }
                ),
                answer("Recovered from format error"),
            ]
        )

        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, LoopStatus.ANSWER_READY)
        self.assertEqual(result.action_count, 2)
        self.assertEqual(result.history[0]["kind"], "invalid_action")
        self.assertIn("unknown action", result.history[0]["error"])
        self.assertIn(
            "invalid_action",
            llm.calls[1][1]["content"],
        )

    def test_llm_failure_is_terminal(self) -> None:
        llm = FakeLLM([LLMError("network unavailable")])

        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, LoopStatus.GENERATOR_FAILED)
        self.assertEqual(result.action_count, 1)
        self.assertIn("network unavailable", result.error)
        self.assertEqual(result.history[0]["kind"], "generator_error")

    def test_action_limit_terminates_repeated_execution(self) -> None:
        action = model_response(
            {
                "plan": "Print again.",
                "action": "run_python",
                "code": "print('again')",
            }
        )
        llm = FakeLLM([action, action, action])
        request = RunRequest(
            question=self.request.question,
            dataset=self.request.dataset,
            workspace=self.request.workspace,
            max_actions=2,
        )

        result = self._loop(llm).run(request, self.prepared, self.skills)

        self.assertEqual(result.status, LoopStatus.ACTION_LIMIT)
        self.assertEqual(result.action_count, 2)
        self.assertIsNone(result.answer)
        self.assertEqual(len(result.history), 2)
        self.assertEqual(len(llm.calls), 2)

    def test_stale_history_is_truncated_at_start(self) -> None:
        self.prepared.history_path.write_text(
            '{"stale": true}\n', encoding="utf-8"
        )
        llm = FakeLLM([answer("Fresh")])

        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        self.assertEqual(result.status, LoopStatus.ANSWER_READY)
        content = self.prepared.history_path.read_text(encoding="utf-8")
        self.assertNotIn("stale", content)
        self.assertEqual(len(content.splitlines()), 1)

    def test_dispatcher_rejects_answers(self) -> None:
        with self.assertRaisesRegex(Exception, "non-executable"):
            self.dispatcher.execute(
                AnswerAction("Done", "answer"),
                workspace=self.prepared.workspace,
            )

    def test_result_serializes_candidate_answer(self) -> None:
        llm = FakeLLM([answer("serializable")])
        result = self._loop(llm).run(
            self.request, self.prepared, self.skills
        )

        payload = result.to_dict()
        self.assertEqual(payload["status"], "answer_ready")
        self.assertEqual(payload["answer"]["answer"], "serializable")
        self.assertEqual(payload["action_count"], 1)


if __name__ == "__main__":
    unittest.main()
