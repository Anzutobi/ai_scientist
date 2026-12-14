"""Claim 退修声明与草案一致性的回归测试。"""
from __future__ import annotations

import unittest

from scientist_core.research.manager import ExperimentManager


class ClaimDisputeTests(unittest.TestCase):
    """声明采纳但字段未变化时，必须返回可记录的修复原因。"""

    def test_unchanged_field_dispute_carries_reason(self):
        manager = ExperimentManager.__new__(ExperimentManager)
        manager.protocol_revision_state = {}
        manager._save = lambda *args, **kwargs: None
        manager._revision_issues = lambda review: {
            "issue-1": {"issue_id": "issue-1", "field": "draft.metrics"}}
        review = {"draft": {"experiment_kind": "PILOT", "metrics": {"accuracy": 1}}, "kind": "experiment"}
        spec = {"experiment_kind": "PILOT", "metrics": {"accuracy": 1}}
        dispute = manager._revision_claim_dispute(
            {}, {"hypothesis_id": "H1"}, review, spec, [{"issue_id": "issue-1", "decision": "adopt"}])
        self.assertFalse(dispute["escalate"])
        self.assertEqual(dispute["fields"], ["metrics"])
        self.assertIn("字段未变化", dispute["reason"])


if __name__ == "__main__":
    unittest.main()
