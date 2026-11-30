# -*- coding: utf-8 -*-
"""ID 生成与校验。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.ids import (  # noqa: E402
    is_cell_id,
    is_claim_id,
    is_evidence_id,
    is_issue_id,
    is_memory_id,
    is_proposal_id,
    next_cell_id,
    next_claim_id,
    next_evidence_id,
    next_issue_id,
    next_memory_id,
    next_proposal_id,
)


class IdTest(unittest.TestCase):
    def test_next_evidence_id_from_strings(self) -> None:
        self.assertEqual(next_evidence_id(["ev-001", "ev-009"]), "ev-010")
        self.assertEqual(next_evidence_id([]), "ev-001")

    def test_next_ids_from_dict_rows(self) -> None:
        rows = [{"issue_id": "iss-003"}, {"issue_id": "iss-001"}]
        self.assertEqual(next_issue_id(rows), "iss-004")

    def test_zero_padding_per_artifact(self) -> None:
        self.assertEqual(next_claim_id([{"claim_id": "c-099"}]), "c-100")
        self.assertEqual(next_proposal_id(["p-007"]), "p-008")
        self.assertEqual(next_memory_id(["m-0009"]), "m-0010")
        self.assertEqual(next_memory_id(["m-9999"]), "m-10000")

    def test_cell_id_has_no_dash(self) -> None:
        self.assertEqual(next_cell_id(["c01", "c09"]), "c10")
        self.assertTrue(is_cell_id("c10"))
        self.assertFalse(is_cell_id("c-010"))

    def test_invalid_values_are_ignored(self) -> None:
        self.assertEqual(next_evidence_id(["nope", "ev-2", "ev-004"]), "ev-005")

    def test_validators(self) -> None:
        self.assertTrue(is_evidence_id("ev-001"))
        self.assertFalse(is_evidence_id("ev-1"))
        self.assertTrue(is_issue_id("iss-001"))
        self.assertTrue(is_claim_id("c-001"))
        self.assertFalse(is_cell_id("c-001"))
        self.assertTrue(is_proposal_id("p-001"))
        self.assertTrue(is_memory_id("m-0001"))
        self.assertFalse(is_memory_id("m-001"))


if __name__ == "__main__":
    unittest.main()
