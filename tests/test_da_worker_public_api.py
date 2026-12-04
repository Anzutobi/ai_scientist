"""Integration tests using only the public da_worker API."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

import da_worker


class ScriptedLLM:
    def __init__(self, actions: Sequence[Mapping[str, object]]):
        self.actions = iter(actions)

    def complete_json(
        self, messages: Sequence[Mapping[str, str]]
    ) -> da_worker.LLMResponse:
        data = dict(next(self.actions))
        return da_worker.LLMResponse(
            data=data,
            content=json.dumps(data),
            model="scripted",
            finish_reason="stop",
        )


class RejectingReviewer:
    def review(self, **context: object) -> da_worker.ReviewResult:
        return da_worker.ReviewResult(
            accepted=False,
            feedback="Needs more detail.",
        )


class PublicApiIntegrationTests(unittest.TestCase):
    def _worker(
        self,
        actions: Sequence[Mapping[str, object]],
        *,
        reviewer: da_worker.Reviewer | None = None,
    ) -> tuple[
        da_worker.DataAnalysisWorker,
        da_worker.SkillRegistry,
    ]:
        skills = da_worker.discover_skills(
            Path(da_worker.__file__).resolve().parent / "skills"
        )
        executor = da_worker.DispatchingExecutor(
            da_worker.PythonExecutor(),
            da_worker.SkillExecutor(skills),
        )
        return (
            da_worker.DataAnalysisWorker(
                da_worker.DeepSeekGenerator(ScriptedLLM(actions)),
                executor,
                reviewer,
            ),
            skills,
        )

    def test_embedded_worker_runs_skill_python_and_finalizes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dataset = root / "input.csv"
            dataset.write_text("name,value\na,1\nb,2\n", encoding="utf-8")
            request = da_worker.RunRequest(
                question="Summarize and analyze the dataset.",
                dataset=dataset,
                workspace=root / "workspace",
            )
            prepared = da_worker.prepare_workspace(request)
            worker, skills = self._worker(
                [
                    {
                        "plan": "Summarize with the skill.",
                        "action": "run_skill",
                        "tool": "summarize_csv",
                        "arguments": {"path": "data/input.csv"},
                    },
                    {
                        "plan": "Write a Python analysis artifact.",
                        "action": "run_python",
                        "code": "from pathlib import Path\n"
                        "Path('analysis.txt').write_text('complete')\n",
                    },
                    {
                        "plan": "Finish.",
                        "action": "answer",
                        "answer": "# Embedded result",
                    },
                ]
            )

            result = worker.run(request, prepared, skills)

            self.assertEqual(result.status, da_worker.RunStatus.COMPLETED)
            self.assertTrue(result.review.accepted)
            self.assertEqual(result.action_count, 3)
            self.assertEqual(
                result.answer_path.read_text(encoding="utf-8"),
                "# Embedded result",
            )
            self.assertEqual(
                (prepared.workspace / "analysis.txt").read_text(),
                "complete",
            )
            metadata = json.loads(
                (prepared.workspace / "run.json").read_text()
            )
            self.assertEqual(metadata["result"]["status"], "completed")
            kinds = [
                json.loads(line)["kind"]
                for line in prepared.history_path.read_text().splitlines()
            ]
            self.assertEqual(kinds, ["execution", "execution", "answer"])
            self.assertEqual(
                len(list((prepared.workspace / "executions").iterdir())),
                2,
            )

    def test_custom_reviewer_can_reject_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dataset = root / "input.csv"
            dataset.write_text("value\n1\n", encoding="utf-8")
            request = da_worker.RunRequest(
                question="Answer.",
                dataset=dataset,
                workspace=root / "workspace",
            )
            prepared = da_worker.prepare_workspace(request)
            worker, skills = self._worker(
                [
                    {
                        "plan": "Answer.",
                        "action": "answer",
                        "answer": "Brief.",
                    }
                ],
                reviewer=RejectingReviewer(),
            )

            result = worker.run(request, prepared, skills)

            self.assertEqual(result.status, da_worker.RunStatus.FAILED)
            self.assertFalse(result.review.accepted)
            self.assertFalse((prepared.workspace / "answer.md").exists())
            metadata = json.loads(
                (prepared.workspace / "run.json").read_text()
            )
            self.assertEqual(
                metadata["result"]["review"]["feedback"],
                "Needs more detail.",
            )


if __name__ == "__main__":
    unittest.main()
