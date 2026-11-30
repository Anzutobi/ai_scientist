# -*- coding: utf-8 -*-
"""完整 JSON Schema 校验：task / evidence / plan / run / issue / proposal / memory。"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core import orchestrator  # noqa: E402
from scientist_core.contracts.loader import (  # noqa: E402
    ContractError,
    schemas_dir,
    validate_artifact,
    validate_jsonl,
)

TASK_YAML = """\
task_id: toy-schema
question: Does schema validation reject malformed artifacts?
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 5
  max_cost_usd: 0.1
"""

EVIDENCE = {
    "evidence_id": "ev-001",
    "source": {"type": "paper", "url": "https://example.org/paper.pdf"},
    "title": "A paper",
    "claim": "Method A improves accuracy",
    "quote": "We observe a 3.2 point gain.",
    "locator": "p.4",
    "stance": "supports",
    "quality": "high",
    "retrieved_at": "2026-11-24T00:00:00Z",
}

PLAN = {
    "protocol_version": "rev-1",
    "question": "Does X improve Y?",
    "hypotheses": [
        {
            "id": "H1",
            "statement": "X improves Y",
            "prediction": "delta >= 0.03",
            "falsification": "95% CI covers 0",
        }
    ],
    "variables": {"independent": ["x"], "dependent": ["y"], "controlled": ["seed"]},
    "baseline": {"name": "B", "why": "public baseline"},
    "data": {"source": "sklearn", "split_policy": "5-fold"},
    "environment": {"python": "3.13"},
    "execution": {"cells": 4, "seeds": [0, 1, 2]},
    "statistics": {"test": "Welch t-test", "alpha": 0.05},
    "budget": {"llm_calls": 10, "wall_minutes": 30, "cost_usd": 0.5},
}

RUN = {
    "run_id": "2026-11-24-001",
    "protocol_sha1": "0" * 40,
    "protocol_match": True,
    "harness": "direct",
    "model": {"id": "local/default"},
    "environment": {"python": "3.13"},
    "data": [{"name": "dataset", "sha256": "a" * 64}],
    "cells": [{"cell_id": "c01", "params": {}, "seed": 0, "status": "ok"}],
    "started_at": "2026-11-24T00:00:00Z",
}

ISSUE = {
    "issue_id": "iss-001",
    "root_cause": "code",
    "retryable": True,
    "learnable": False,
    "severity": "major",
    "evidence": ["experiment/raw/c01.jsonl:1"],
    "impact": "one cell dominates the effect",
    "action": "rerun c01 and recompute",
    "needs_rerun": True,
    "rerun_cells": ["c01"],
}

PROPOSAL = {
    "proposal_id": "p-001",
    "class": "skill",
    "target": "skills/literature-review/SKILL.md#Step 2",
    "problem": "too few papers reach synthesis",
    "change": "add a relevance score before extraction",
    "expected_effect": "evidence utilization >= 0.3",
    "eval": {
        "tasks": ["evals/tasks/toy-mlp-lr.yaml"],
        "metric": "evidence_utilization",
        "n": 3,
    },
    "rollback": "restore the file to its previous sha1",
    "status": "proposed",
}

MEMORY = {
    "memory_id": "m-0001",
    "kind": "episode",
    "title": "toy run summary",
    "body": "This run reached DONE without model calls.",
    "scope": {"domain": "machine-learning"},
    "provenance": {"source_runs": ["2026-11-24-001"]},
    "outcome": "worked",
    "status": "active",
    "created_at": "2026-11-24T12:00:00Z",
}


class SchemaValidationTest(unittest.TestCase):
    def test_schemas_dir_is_project_schemas(self) -> None:
        self.assertEqual(schemas_dir().name, "schemas")
        self.assertTrue((schemas_dir() / "task.schema.json").is_file())

    def test_valid_artifacts_pass(self) -> None:
        for name, data in (
            ("evidence", EVIDENCE),
            ("plan", PLAN),
            ("run", RUN),
            ("issue", ISSUE),
            ("proposal", PROPOSAL),
            ("memory", MEMORY),
        ):
            with self.subTest(artifact=name):
                validate_artifact(name, data)

    def test_evidence_requires_quote_and_traceable_source(self) -> None:
        without_quote = copy.deepcopy(EVIDENCE)
        del without_quote["quote"]
        with self.assertRaises(ContractError):
            validate_artifact("evidence", without_quote)

        no_url = copy.deepcopy(EVIDENCE)
        no_url["source"] = {"type": "paper"}
        with self.assertRaises(ContractError):
            validate_artifact("evidence", no_url)

    def test_jsonl_error_reports_line_number(self) -> None:
        bad = copy.deepcopy(EVIDENCE)
        del bad["locator"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.jsonl"
            path.write_text(
                json.dumps(EVIDENCE) + "\n" + json.dumps(bad) + "\n", encoding="utf-8"
            )
            with self.assertRaises(ContractError) as ctx:
                validate_jsonl(path, "evidence")
            self.assertIn(":2:", str(ctx.exception))

    def test_plan_requires_falsification(self) -> None:
        bad = copy.deepcopy(PLAN)
        del bad["hypotheses"][0]["falsification"]
        with self.assertRaises(ContractError):
            validate_artifact("plan", bad)

    def test_run_failed_cell_requires_classification(self) -> None:
        bad = copy.deepcopy(RUN)
        bad["cells"] = [{"cell_id": "c01", "params": {}, "seed": 0, "status": "error"}]
        with self.assertRaises(ContractError):
            validate_artifact("run", bad)

        bad["cells"][0].update({"root_cause": "code", "retryable": True, "learnable": False})
        validate_artifact("run", bad)

    def test_scientific_outcome_is_conditional(self) -> None:
        missing = copy.deepcopy(ISSUE)
        missing["root_cause"] = "scientific"
        with self.assertRaises(ContractError):
            validate_artifact("issue", missing)

        scientific = copy.deepcopy(missing)
        scientific["scientific_outcome"] = "negative"
        validate_artifact("issue", scientific)

        wrong = copy.deepcopy(scientific)
        wrong["root_cause"] = "code"
        with self.assertRaises(ContractError):
            validate_artifact("issue", wrong)

    def test_proposal_requires_rollback(self) -> None:
        bad = copy.deepcopy(PROPOSAL)
        del bad["rollback"]
        with self.assertRaises(ContractError):
            validate_artifact("proposal", bad)

    def test_memory_requires_provenance(self) -> None:
        bad = copy.deepcopy(MEMORY)
        bad["provenance"] = {"source_runs": []}
        with self.assertRaises(ContractError):
            validate_artifact("memory", bad)

    def test_validate_artifacts_by_run_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = root / "task.yaml"
            task.write_text(TASK_YAML, encoding="utf-8")
            run_dir = orchestrator.create_run(task, root / "runs")

            (run_dir / "literature").mkdir()
            (run_dir / "literature" / "evidence.jsonl").write_text(
                json.dumps(EVIDENCE) + "\n", encoding="utf-8"
            )

            counts = orchestrator.validate_artifacts(run_dir)
            self.assertEqual(counts["task"], 1)
            self.assertEqual(counts["evidence"], 1)
            self.assertNotIn("plan", counts)


if __name__ == "__main__":
    unittest.main()
