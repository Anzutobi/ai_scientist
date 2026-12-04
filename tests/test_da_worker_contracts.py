"""Contract tests for the da-worker package foundation."""

from __future__ import annotations

import json
import math
import unittest
from pathlib import Path
from unittest.mock import patch

import da_worker
from da_worker import (
    AnswerAction,
    ConfigurationError,
    ContractError,
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    DeepSeekConfig,
    DeepSeekFlashClient,
    ExecutionResult,
    LLMError,
    LLMResponse,
    PreparedWorkspace,
    ReviewResult,
    RunPythonAction,
    RunRequest,
    RunResult,
    RunSkillAction,
    RunStatus,
    WorkspaceError,
    initialize_run,
    parse_action,
    prepare_workspace,
)


class PublicApiTests(unittest.TestCase):
    def test_public_exports(self) -> None:
        expected = {
            "Action",
            "ActionFormatError",
            "AnswerAction",
            "ChatMessage",
            "ConfigurationError",
            "ContractError",
            "DEEPSEEK_BASE_URL",
            "DEEPSEEK_MODEL",
            "DeepSeekConfig",
            "DeepSeekFlashClient",
            "DeepSeekGenerator",
            "DataAnalysisWorker",
            "DispatchingExecutor",
            "ExecutionResult",
            "ExecutionError",
            "Executor",
            "FinalizationError",
            "Generator",
            "GeneratorError",
            "GeneratorLoop",
            "LLMClient",
            "LLMError",
            "LLMResponse",
            "LoopError",
            "LoopResult",
            "LoopStatus",
            "NoopReviewer",
            "PreparedWorkspace",
            "PromptError",
            "PromptLimits",
            "PythonExecutor",
            "ReviewResult",
            "Reviewer",
            "ReviewerError",
            "RunPythonAction",
            "RunRequest",
            "RunResult",
            "RunSkillAction",
            "RunStatus",
    "SKILL_FILENAME",
    "Skill",
    "SkillError",
            "SkillExecutor",
    "SkillRegistry",
    "SkillTool",
            "WorkspaceError",
            "build_generator_messages",
    "discover_skills",
            "initialize_run",
            "parse_action",
            "prepare_workspace",
        }
        self.assertTrue(expected.issubset(set(da_worker.__all__)))


class RunRequestTests(unittest.TestCase):
    def test_defaults_and_paths(self) -> None:
        request = RunRequest(
            question="  What changed?  ",
            dataset="data.csv",
            workspace="runs/001",
        )
        self.assertEqual(request.question, "What changed?")
        self.assertEqual(request.dataset, Path("data.csv"))
        self.assertEqual(request.workspace, Path("runs/001"))
        self.assertEqual(request.skills_dir, Path("skills"))
        self.assertEqual(request.iteration, 1)
        self.assertEqual(request.max_actions, 8)
        self.assertEqual(request.timeout_seconds, 60.0)

    def test_serialization_round_trip(self) -> None:
        request = RunRequest(
            question="Summarize the trends",
            dataset=Path("input/data.csv"),
            workspace=Path("runs/example"),
            skills_dir=Path("custom-skills"),
            iteration=2,
            max_actions=4,
            timeout_seconds=12.5,
        )
        restored = RunRequest.from_dict(json.loads(json.dumps(request.to_dict())))
        self.assertEqual(restored, request)

    def test_invalid_requests(self) -> None:
        cases = (
            {"question": " ", "dataset": "x", "workspace": "y"},
            {"question": "q", "dataset": "", "workspace": "y"},
            {"question": "q", "dataset": "x", "workspace": " "},
            {"question": "q", "dataset": "x", "workspace": "y", "iteration": 0},
            {"question": "q", "dataset": "x", "workspace": "y", "iteration": True},
            {"question": "q", "dataset": "x", "workspace": "y", "max_actions": 0},
            {"question": "q", "dataset": "x", "workspace": "y", "max_actions": False},
            {"question": "q", "dataset": "x", "workspace": "y", "timeout_seconds": 0},
            {
                "question": "q",
                "dataset": "x",
                "workspace": "y",
                "timeout_seconds": math.inf,
            },
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ContractError):
                RunRequest(**kwargs)


class ActionTests(unittest.TestCase):
    def test_parse_all_action_types_from_mappings(self) -> None:
        python_action = parse_action(
            {"plan": "Inspect data", "action": "run_python", "code": "print(1)"}
        )
        skill_action = parse_action(
            {
                "plan": "Profile data",
                "action": "run_skill",
                "tool": "profile",
                "arguments": {"path": "data/input.csv"},
            }
        )
        answer_action = parse_action(
            {"plan": "Report", "action": "answer", "answer": "# Result"}
        )

        self.assertEqual(
            python_action, RunPythonAction("Inspect data", "print(1)")
        )
        self.assertEqual(
            skill_action,
            RunSkillAction(
                "Profile data", "profile", {"path": "data/input.csv"}
            ),
        )
        self.assertEqual(answer_action, AnswerAction("Report", "# Result"))

    def test_parse_all_action_types_from_json(self) -> None:
        payloads = (
            {"plan": "p", "action": "run_python", "code": "pass"},
            {"plan": "p", "action": "run_skill", "tool": "inspect"},
            {"plan": "p", "action": "answer", "answer": "done"},
        )
        parsed = [parse_action(json.dumps(item)) for item in payloads]
        self.assertEqual(
            [type(item) for item in parsed],
            [RunPythonAction, RunSkillAction, AnswerAction],
        )
        self.assertEqual(parsed[1].arguments, {})

    def test_action_serialization_round_trip(self) -> None:
        actions = (
            RunPythonAction("Inspect", "print('ok')"),
            RunSkillAction("Profile", "profile", {"path": "data.csv"}),
            AnswerAction("Conclude", "# Answer"),
        )
        for action in actions:
            with self.subTest(action=action.action_type):
                restored = parse_action(json.dumps(action.to_dict()))
                self.assertEqual(restored, action)

    def test_rejects_malformed_actions(self) -> None:
        cases = (
            "{not json",
            "[]",
            {},
            {"action": "answer", "answer": "done"},
            {"plan": "", "action": "answer", "answer": "done"},
            {"plan": "p", "action": "unknown"},
            {"plan": "p", "action": "run_python"},
            {"plan": "p", "action": "run_python", "code": " "},
            {"plan": "p", "action": "run_skill"},
            {"plan": "p", "action": "run_skill", "tool": "x", "arguments": []},
            {"plan": "p", "action": "answer"},
            {"plan": "p", "action": "answer", "answer": " "},
            {"plan": "p", "action": "answer", "answer": "x", "extra": True},
        )
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(ContractError):
                parse_action(payload)


class ResultTests(unittest.TestCase):
    def test_execution_result_round_trip(self) -> None:
        result = ExecutionResult(
            ok=False,
            exit_code=1,
            stdout="out",
            stderr="err",
            timed_out=False,
            artifact_dir=Path("runs/example/executions/run-1"),
        )
        restored = ExecutionResult.from_dict(
            json.loads(json.dumps(result.to_dict()))
        )
        self.assertEqual(restored, result)

    def test_review_result_round_trip(self) -> None:
        result = ReviewResult(accepted=False, feedback="Missing evidence")
        restored = ReviewResult.from_dict(json.loads(json.dumps(result.to_dict())))
        self.assertEqual(restored, result)

    def test_run_result_round_trip(self) -> None:
        result = RunResult(
            status=RunStatus.COMPLETED,
            workspace=Path("runs/example"),
            answer_path=Path("runs/example/answer.md"),
            action_count=3,
            iteration=1,
            review=ReviewResult(accepted=True),
        )
        restored = RunResult.from_dict(json.loads(json.dumps(result.to_dict())))
        self.assertEqual(restored, result)
        self.assertEqual(restored.status, RunStatus.COMPLETED)

    def test_rejects_invalid_results(self) -> None:
        with self.assertRaises(ContractError):
            RunResult(status="unknown", workspace="runs/example")
        with self.assertRaises(ContractError):
            ExecutionResult(ok=True, exit_code=True)
        with self.assertRaises(ContractError):
            ReviewResult(accepted="yes")

    def test_contracts_and_parsing_do_not_touch_files_or_models(self) -> None:
        with patch("builtins.open", side_effect=AssertionError("filesystem access")):
            request = RunRequest(
                question="Question",
                dataset="input.csv",
                workspace="runs/example",
            )
            action = parse_action(
                {"plan": "Answer", "action": "answer", "answer": "Result"}
            )
            result = RunResult(
                status="completed",
                workspace=request.workspace,
                answer_path=Path(request.workspace) / "answer.md",
                action_count=1,
                review=ReviewResult(accepted=True),
            )
        self.assertIsInstance(action, AnswerAction)
        self.assertEqual(result.status, RunStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
