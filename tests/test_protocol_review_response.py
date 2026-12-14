"""协议审稿回复的结构与证据引用校验测试。"""
from __future__ import annotations

import unittest

from scientist_core.research.protocol_management import review_response_problem


def review(**overrides) -> dict:
    payload = {
        "verdict": "NEEDS_REVISION", "reason": "草案仍缺少独立对照。",
        "issues": [{"issue_id": "missing-control", "category": "protocol",
                    "field": "baseline_ref", "reason": "缺少独立对照", "action": "补充基线方法"}],
        "evidence_refs": [],
    }
    payload.update(overrides)
    return payload


class ReviewResponseTests(unittest.TestCase):
    """审稿回复必须可定位、可核验，并允许草案内的数据标识。"""

    def test_accepts_dataset_and_hypothesis_identifiers(self):
        """草案里的 dataset_ref/hypothesis_id 可作为可核验引用。"""
        self.assertEqual(review_response_problem(review(evidence_refs=["input:dataset", "H1"]),
                                                 {"input:dataset", "H1"}), "")

    def test_rejects_unknown_evidence_identifier(self):
        problem = review_response_problem(review(evidence_refs=["not-in-input"]), {"P1"})
        self.assertIn("输入之外", problem)

    def test_requires_issue_for_revision_verdict(self):
        problem = review_response_problem(review(issues=[]), set())
        self.assertIn("至少包含一条 issue", problem)

    def test_approved_review_may_have_no_issues(self):
        self.assertEqual(review_response_problem(
            {"verdict": "APPROVED", "reason": "协议已满足预登记条件。", "issues": [], "evidence_refs": []}, set()), "")

    def test_issue_must_name_field_and_action(self):
        problem = review_response_problem(
            review(issues=[{"issue_id": "x", "field": "", "reason": "r", "action": "a"}]), set())
        self.assertIn("field", problem)


if __name__ == "__main__":
    unittest.main()
