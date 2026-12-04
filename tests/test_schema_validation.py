# -*- coding: utf-8 -*-
"""完整 JSON Schema 校验：task / evidence / plan / run / issue / case / factor / proposal / memory。"""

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

CASE = {
    "case_id": "case-001",
    "kind": "bad",
    "source": {
        "run_id": "2026-11-24-001",
        "cell_id": "c01",
        "seed": 0,
        "record": 1,
        "path": "experiment/raw/c01.jsonl",
    },
    "observation": "false negatives cluster near threshold 0.42",
    "expectation": "pre-registered threshold 0.5 is optimal",
    "gap": "best observed threshold is lower than pre-registered",
    "selection_rule": "top-1 by |threshold - 0.5|",
    "evidence": ["experiment/raw/c01.jsonl:1"],
    "linked_issues": ["iss-001"],
    "exploratory": True,
    "created_at": "2026-11-24T00:00:00Z",
}

FACTOR = {
    "factor_id": "fac-001",
    "statement": "a fixed 0.5 threshold underestimates minority recall under imbalance",
    "level": "analysis",
    "mechanism": "class imbalance shifts the decision boundary toward the majority class",
    "supports": ["case-001"],
    "controls": ["case-002"],
    "confidence": "medium",
    "status": "exploratory",
    "evidence": ["analysis/stats.json#/recall_minority"],
    "falsification": "threshold sweep on c02 should move the optimum away from 0.5",
    "feedback": {
        "action": "pre-register a threshold selection rule in the next revision",
        "target": "plan/protocol.json#/statistics",
        "verification": "new revision reproduces the optimum and keeps good-case score",
        "expected_effect": "minority recall +0.05, macro-F1 not lower",
        "scope": "plan",
        "requires_plan_revision": True,
        "status": "proposed",
    },
    "human_confirmed": False,
    "created_at": "2026-11-24T00:00:00Z",
}

CLAIM = {
    "claim_id": "c-001",
    "text": "H1 supported: mean paired difference is 0.10 (95% CI [0.02, 0.18]).",
    "type": "confirmatory",
    "supports": ["H1"],
    "evidence": [
        {"kind": "stats", "ref": "analysis/stats.json#/hypotheses/0"},
        {"kind": "run", "ref": "experiment/raw/c01.jsonl"},
        {"kind": "literature", "ref": "evidence:ev-001"},
    ],
    "uncertainty": "n=5; single dataset; CI reported.",
    "section": "Results",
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
            ("case", CASE),
            ("factor", FACTOR),
            ("claim", CLAIM),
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

    def test_case_requires_reproducible_selection_rule(self) -> None:
        bad = copy.deepcopy(CASE)
        del bad["selection_rule"]
        with self.assertRaises(ContractError):
            validate_artifact("case", bad)

        no_good = copy.deepcopy(CASE)
        no_good["kind"] = "good"
        no_good["gap"] = "why this run is a usable control"
        validate_artifact("case", no_good)

    def test_factor_requires_controls_and_falsification(self) -> None:
        no_controls = copy.deepcopy(FACTOR)
        no_controls["controls"] = []
        with self.assertRaises(ContractError):
            validate_artifact("factor", no_controls)

        no_falsification = copy.deepcopy(FACTOR)
        del no_falsification["falsification"]
        with self.assertRaises(ContractError):
            validate_artifact("factor", no_falsification)

    def test_confirmatory_factor_requires_hypothesis_ref(self) -> None:
        bad = copy.deepcopy(FACTOR)
        bad["status"] = "confirmatory"
        with self.assertRaises(ContractError):
            validate_artifact("factor", bad)

        ok = copy.deepcopy(bad)
        ok["hypothesis_ref"] = "H1"
        validate_artifact("factor", ok)

    def test_diag_feedback_cannot_be_adopted(self) -> None:
        bad = copy.deepcopy(FACTOR)
        bad["feedback"]["status"] = "adopted"
        with self.assertRaises(ContractError):
            validate_artifact("factor", bad)

    def test_claim_requires_evidence_and_uncertainty(self) -> None:
        bad = copy.deepcopy(CLAIM)
        bad["evidence"] = []
        with self.assertRaises(ContractError):
            validate_artifact("claim", bad)

        no_uncertainty = copy.deepcopy(CLAIM)
        del no_uncertainty["uncertainty"]
        with self.assertRaises(ContractError):
            validate_artifact("claim", no_uncertainty)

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

            analysis = run_dir / "analysis"
            analysis.mkdir()
            (analysis / "issues.jsonl").write_text(
                json.dumps(ISSUE) + "\n", encoding="utf-8"
            )
            (analysis / "cases.jsonl").write_text(
                json.dumps(CASE) + "\n", encoding="utf-8"
            )
            (analysis / "factors.jsonl").write_text(
                json.dumps(FACTOR) + "\n", encoding="utf-8"
            )
            counts = orchestrator.validate_artifacts(run_dir)
            self.assertEqual(counts["issue"], 1)
            self.assertEqual(counts["case"], 1)
            self.assertEqual(counts["factor"], 1)

            paper = run_dir / "paper"
            paper.mkdir()
            (paper / "claims.jsonl").write_text(
                json.dumps(CLAIM) + "\n", encoding="utf-8"
            )
            counts = orchestrator.validate_artifacts(run_dir)
            self.assertEqual(counts["claim"], 1)


if __name__ == "__main__":
    unittest.main()
