"""协议审稿回复的结构与证据引用校验测试。"""
from __future__ import annotations

import unittest

from scientist_core.research.protocol_management import (
    normalize_review_response, review_response_problem,
)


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
    """审稿回复结构必须可推进，但不以格式细节拒绝合法的科学判断。"""

    def test_accepts_dataset_and_hypothesis_identifiers(self):
        """草案里的 dataset_ref/hypothesis_id 可作为可核验引用。"""
        self.assertEqual(review_response_problem(review(evidence_refs=["input:dataset", "H1"]),
                                                 {"input:dataset", "H1"}), "")
        normalized = normalize_review_response(
            review(evidence_refs=["input:dataset", "H1"]), {"input:dataset", "H1"})
        self.assertEqual(normalized["evidence_refs"], ["input:dataset", "H1"])

    def test_unknown_evidence_identifier_is_recorded_not_blocking(self):
        """未知证据引用只做过滤和记录，不再拒绝整份审稿回复。"""
        payload = review(evidence_refs=["not-in-input", "P1"])
        self.assertEqual(review_response_problem(payload, {"P1"}), "")
        normalized = normalize_review_response(payload, {"P1"})
        self.assertEqual(normalized["evidence_refs"], ["P1"])
        self.assertEqual(normalized["ignored_evidence_refs"], ["not-in-input"])

    def test_revision_verdict_without_issue_is_normalized(self):
        """退修裁决没有列出问题对象时，用裁决理由生成一条可推进的问题。"""
        payload = review(issues=[])
        self.assertEqual(review_response_problem(payload, set()), "")
        normalized = normalize_review_response(payload, set())
        self.assertEqual(normalized["verdict"], "NEEDS_REVISION")
        self.assertEqual(len(normalized["issues"]), 1)
        self.assertEqual(normalized["issues"][0]["category"], "protocol")
        self.assertEqual(normalized["issues"][0]["severity"], "blocking")
        self.assertEqual(normalized["issues"][0]["blocking_scope"], ["PILOT", "CONFIRMATION"])

    def test_approved_review_may_have_no_issues(self):
        self.assertEqual(review_response_problem(
            {"verdict": "APPROVED", "reason": "协议已满足预登记条件。", "issues": [], "evidence_refs": []}, set()), "")

    def test_issue_metadata_is_normalized(self):
        """问题字段缺失时补齐定位与严重性，保留原有 ID、理由和动作。"""
        normalized = normalize_review_response(
            review(issues=[{"issue_id": "x", "field": "", "reason": "r", "action": "a"}]), set())
        issue = normalized["issues"][0]
        self.assertEqual(issue["issue_id"], "x")
        self.assertEqual(issue["field"], "/")
        self.assertEqual(issue["reason"], "r")
        self.assertEqual(issue["action"], "a")
        self.assertEqual(issue["category"], "protocol")
        self.assertEqual(issue["severity"], "blocking")
        self.assertEqual(issue["blocking_scope"], ["PILOT", "CONFIRMATION"])

    def test_missing_verdict_is_safely_normalized(self):
        """裁决缺失时按需要修订处理并留下说明，不因程序校验卡死候选。"""
        normalized = normalize_review_response({"reason": "需要补充对照。"}, set())
        self.assertEqual(normalized["verdict"], "NEEDS_REVISION")
        self.assertIn("按需修订处理", normalized["reason"])
        self.assertEqual(normalized["normalization_notes"],
                         ["verdict 缺失或无法识别，按 NEEDS_REVISION 处理。"])
        self.assertEqual(len(normalized["issues"]), 1)

    def test_empty_or_non_object_reply_is_rejected(self):
        self.assertEqual(review_response_problem({}, set()), "审稿回复为空")
        self.assertEqual(review_response_problem([], set()), "没有返回 JSON 对象")


if __name__ == "__main__":
    unittest.main()
