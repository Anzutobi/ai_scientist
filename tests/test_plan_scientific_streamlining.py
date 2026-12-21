# -*- coding: utf-8 -*-
"""Minimal tests for streamlined scientific protocol review and patches."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scientist_core.contracts.loader import ContractError, read_json, write_json_atomic, write_jsonl_atomic
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import (
    PlannerError,
    ResearchPlanner,
    _apply_experiment_patch,
)
from scientist_core.research.protocol_management import ProtocolManagement
from scientist_core.research.scientific_protocol import (
    DesignPending,
    apply_scientific_protocol_patch,
)
from tests.test_scientific_protocol import design_fixture


APPROVE = {"verdict": "APPROVED", "reason": "The design is acceptable.", "issues": [],
           "evidence_refs": []}


class ScientificProtocolPatchTests(unittest.TestCase):
    def test_patch_merges_object_and_json_pointer_without_touching_identity(self):
        base = {"protocol_id": "p1", "version": 1, "research_id": "r1", "hypothesis_id": "H1",
                "design": {"overview": "old", "arms": ["A", "B"]},
                "procedure": ["step 1"], "analysis_plan": {"comparison": "paired"}}
        merged = apply_scientific_protocol_patch(base, {
            "design": {"overview": "new", "arms": ["A", "B"]},
        })
        self.assertEqual(merged["design"]["overview"], "new")
        self.assertEqual(merged["protocol_id"], "p1")

        merged = apply_scientific_protocol_patch(base, [
            {"path": "/procedure/0", "op": "replace", "value": "step 1 revised"},
            {"path": "/analysis_plan/minimum_effect", "op": "add", "value": 0.02},
        ])
        self.assertEqual(merged["procedure"], ["step 1 revised"])
        self.assertEqual(merged["analysis_plan"]["minimum_effect"], 0.02)

        with self.assertRaisesRegex(ContractError, "身份字段"):
            apply_scientific_protocol_patch(base, {"hypothesis_id": "H2"})
        with self.assertRaisesRegex(ContractError, "身份字段"):
            apply_scientific_protocol_patch(base, [{"path": "/version", "value": 9}])

    def test_planner_revision_requests_delta_and_merges_it(self):
        draft = design_fixture("How do the groups compare?", "cohort", ["macro_f1"])
        issues = [{"issue_id": "analysis", "category": "protocol", "field": "analysis_plan",
                   "reason": "The paired comparison is unclear.", "action": "Specify paired differences.",
                   "severity": "blocking", "blocking_scope": ["PILOT", "CONFIRMATION"]}]
        payloads = []

        def respond(messages):
            payloads.append(json.loads(messages[-1]["content"]))
            if len(payloads) == 1:
                return {"scientific_protocol": draft}
            return {
                "scientific_protocol_patch": {"analysis_plan": {"comparison": "paired differences"}},
                "revision_responses": [{"issue_id": "analysis", "decision": "adopt",
                                        "reason": "Specified the paired analysis."}],
            }

        planner = ResearchPlanner(respond)
        brief = ResearchBrief(draft["research_question"], "machine-learning", {}, {})
        identity = {"protocol_id": "r1-H1", "research_id": "r1", "hypothesis_id": "H1", "version": 2}
        result = planner.design_scientific_protocol(
            brief, {"hypothesis_id": "H1"}, [{"paper_id": "P1", "title": "Paper"}],
            {"draft": draft, "issues": issues}, identity=identity,
        )
        self.assertIn("scientific_protocol_patch", result)
        self.assertEqual(result["scientific_protocol"]["analysis_plan"],
                         {"comparison": "paired differences"})
        self.assertEqual(payloads[-1]["base_protocol"], draft)
        self.assertEqual(payloads[-1]["previous_review"]["issues"][0]["issue_id"], "analysis")
        self.assertNotIn("draft", payloads[-1]["previous_review"])


class ScientificReviewStreamliningTests(unittest.TestCase):
    def test_review_uses_one_revision_compact_evidence_and_compact_checkpoint(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            draft = design_fixture("How do the groups compare?", "cohort", ["macro_f1"])
            revised = {**draft, "analysis_plan": {"comparison": "paired differences"}}
            brief = ResearchBrief(draft["research_question"], "machine-learning", {}, {})
            issue = {"issue_id": "analysis", "category": "protocol", "field": "analysis_plan",
                     "reason": "The paired comparison is unclear.", "action": "Specify paired differences.",
                     "severity": "blocking", "blocking_scope": ["PILOT", "CONFIRMATION"]}
            seen = []

            def reviewer(messages):
                request = json.loads(messages[-1]["content"])
                if request["protocol_review_kind"] == "charter":
                    return APPROVE
                seen.append(request)
                return {"verdict": "NEEDS_REVISION", "reason": "The analysis plan is unclear.",
                        "issues": [issue], "evidence_refs": []}

            planner = Mock()
            planner.design_scientific_protocol.side_effect = [
                {"scientific_protocol": draft},
                {"scientific_protocol_patch": {"analysis_plan": revised["analysis_plan"]},
                 "revision_responses": [{"issue_id": "analysis", "decision": "adopt",
                                         "reason": "Specified the paired analysis."}]},
            ]
            protocol = ProtocolManagement(
                root, {"run_id": "research-123"},
                {"question": brief.research_question, "domain": "machine-learning",
                 "constraints": {}, "budget": {}, "deliverables": []},
                reviewer, "fixture",
            )
            evidence = [{"paper_id": "P1", "title": "Paper", "authors": ["Hidden author"],
                         "claim": "Relevant claim", "quote": "Relevant quote", "quality": "high",
                         "source": {"url": "https://example.org"}}]
            audit = {"statistics": {"rows_checked": 40}, "feasibility": {"verdict": "SUITABLE",
                                                                         "reason": "Fields are available."}}
            with self.assertRaises(DesignPending) as blocked:
                protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, evidence, [],
                                    dataset_audit=audit)
            self.assertEqual(blocked.exception.code, "SCIENTIFIC_REVIEW")
            self.assertEqual(planner.design_scientific_protocol.call_count, 2)
            for call in planner.design_scientific_protocol.call_args_list:
                self.assertEqual(call.kwargs["dataset_audit"], audit)
            self.assertEqual(len(seen), 2)
            for request in seen:
                self.assertEqual(request["evidence"][0]["paper_id"], "P1")
                self.assertNotIn("authors", request["evidence"][0])
                self.assertNotIn("quality", request["evidence"][0])
            first_feedback = planner.design_scientific_protocol.call_args_list[0]
            self.assertIsNone(first_feedback.args[3])
            second_feedback = planner.design_scientific_protocol.call_args_list[1].args[3]
            self.assertNotIn("context", second_feedback)
            self.assertNotIn("evidence", second_feedback)
            checkpoint = read_json(root / "H1/protocols/scientific-draft.json")
            self.assertNotIn("scientific_protocol", checkpoint["response"])
            self.assertIn("scientific_protocol_patch", checkpoint["response"])
            record = read_json(root / "H1/protocols/scientific-v002.json")
            self.assertEqual(record["context"]["patch_summary"]["format"], "patch")
            self.assertEqual(record["context"]["patch_summary"]["changed_fields"], ["analysis_plan"])
            self.assertNotIn("capabilities", record["context"])
            self.assertNotIn("authors", record["evidence"][0])


class ExperimentPatchAndContextTests(unittest.TestCase):
    def test_experiment_patch_merges_objects_and_json_pointers(self):
        base = {"experiment_id": "EXP1", "experiment_kind": "PILOT",
                "controls": {"same_mask": False, "paired_seed": True},
                "statistical_plan": {"test": "paired_t_test", "alpha": 0.05}}
        merged = _apply_experiment_patch(base, {
            "controls": {"same_mask": True},
            "statistical_plan": {"alpha": 0.025},
        })
        self.assertEqual(merged["controls"], {"same_mask": True, "paired_seed": True})
        self.assertEqual(merged["statistical_plan"], {"test": "paired_t_test", "alpha": 0.025})
        merged = _apply_experiment_patch(base, [
            {"path": "/controls/paired_seed", "op": "replace", "value": False},
            {"path": "/statistical_plan/test", "op": "replace", "value": "sign_test"},
        ])
        self.assertFalse(merged["controls"]["paired_seed"])
        self.assertEqual(merged["statistical_plan"]["test"], "sign_test")
        with self.assertRaisesRegex(PlannerError, "冻结或系统字段"):
            _apply_experiment_patch(base, {"experiment_id": "EXP2"})
        with self.assertRaisesRegex(PlannerError, "冻结或系统字段"):
            _apply_experiment_patch(base, [{"path": "/protocol_binding", "value": {}}])
        with self.assertRaisesRegex(PlannerError, "冻结或系统字段"):
            _apply_experiment_patch(base, {"generated_plan": {}})

    def test_manager_scientific_evidence_merges_abstract_and_fulltext_and_reports_missing(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            write_jsonl_atomic(root / "literature/evidence.jsonl", [{
                "evidence_id": "EV_001", "title": "Related paper",
                "claim": "Abstract claim", "quote": "Abstract quote.",
                "source": {"doi": "10.1/x"},
            }])
            class DummyManager:
                def __init__(self):
                    self.root = root
                def _benchmark_evidence(self, hypothesis):
                    return [{"paper_id": "doi:10.1/x", "title": "Related paper",
                             "source_url": "https://example.org/paper",
                             "fields": {"methods": [{"value": "M", "quote": "Method quote.",
                                                      "locator": "section:Method", "evidence_level": "FULLTEXT_QUOTED"}]}}]
            rows, missing = ExperimentManager._scientific_evidence(
                DummyManager(), {"related_evidence_ids": ["EV_001", "EV_MISSING"]},
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["evidence_id"], "EV_001")
            self.assertIn("fields", rows[0])
            self.assertEqual(missing, ["EV_MISSING"])

    def test_experiment_review_compacts_evidence_and_stored_context(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            protocol = ProtocolManagement(
                root, {"run_id": "research-123"},
                {"question": "Does the method work?", "domain": "machine-learning",
                 "constraints": {}, "budget": {}, "deliverables": []},
                lambda _: APPROVE, "fixture",
            )
            context = {
                "scientific_protocol": {"protocol_id": "p", "version": 1, "design": "paired"},
                "scientific_protocol_ref": {"path": "H1/protocols/scientific-v001.json", "version": 1},
                "approved_evaluation": {"generated_plan": {"task_type": "classification"}},
                "controller_data_interventions": [],
                "controller_metrics": {},
            }
            record = protocol._review(
                "experiment", {"experiment_kind": "PILOT"}, {}, [
                    {"paper_id": "P1", "title": "Paper", "authors": ["Hidden"],
                     "claim": "Claim", "quote": "Quote", "fields": {"metrics": [
                         {"value": "accuracy", "quote": "accuracy quote", "evidence_level": "FULLTEXT_QUOTED"}]}},
                ], [], context,
            )
            self.assertNotIn("authors", record["evidence"][0])
            self.assertIn("fields", record["evidence"][0])
            self.assertNotIn("scientific_protocol", record["context"])
            self.assertIn("scientific_protocol_sha256", record["context"])
            self.assertEqual(record["context"]["scientific_protocol_summary"]["protocol_id"], "p")


if __name__ == "__main__":
    unittest.main()
