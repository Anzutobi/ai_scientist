# -*- coding: utf-8 -*-
"""WRITE：LaTeX 论文、claims、表格、图与门禁。"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import load_task, validate_jsonl  # noqa: E402
from scientist_core.stages.base import StageContext, derive_verdict  # noqa: E402
from scientist_core.stages.diag import DiagStage  # noqa: E402
from scientist_core.stages.registry import build_registry  # noqa: E402
from scientist_core.stages.stubs import StubStage  # noqa: E402
from scientist_core.stages.write import WriteStage  # noqa: E402
from tests.test_diag import _write_fixture  # noqa: E402
from tests.test_schema_validation import EVIDENCE  # noqa: E402


def _context(root: Path) -> StageContext:
    return StageContext(run_dir=root, task=load_task(root / "task.yaml"), state={})


def _add_evidence(root: Path) -> None:
    literature = root / "literature"
    literature.mkdir(exist_ok=True)
    rows = []
    for index in (1, 2):
        row = dict(EVIDENCE)
        row["evidence_id"] = f"ev-{index:03d}"
        rows.append(json.dumps(row, ensure_ascii=False) + "\n")
    (literature / "evidence.jsonl").write_text("".join(rows), encoding="utf-8")


class WriteStageTest(unittest.TestCase):
    def test_supported_run_produces_latex_tables_and_figures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _add_evidence(root)
            diag = DiagStage().run(_context(root))
            self.assertEqual(derive_verdict(diag.checks), "PASS")

            result = WriteStage().run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            paper = root / "paper"
            for name in (
                "paper.tex",
                "paper.template.tex",
                "paper.md",
                "claims.jsonl",
                "narration.json",
                "refs.bib",
                "README.md",
                "Makefile",
                "build.ps1",
                "checklist.md",
            ):
                self.assertTrue((paper / name).is_file(), name)
            self.assertEqual(validate_jsonl(paper / "claims.jsonl", "claim"), 1)
            narration = json.loads((paper / "narration.json").read_text(encoding="utf-8"))
            self.assertFalse(narration["used"])
            self.assertEqual(narration["reason"], "disabled")

            tex = (paper / "paper.tex").read_text(encoding="utf-8")
            self.assertIn(r"\begin{document}", tex)
            self.assertIn(r"\section{结果}", tex)
            self.assertIn(r"\input{tables/hypotheses.tex}", tex)
            self.assertIn(r"\includegraphics", tex)
            self.assertIn(r"\cite{ev-001}", tex)
            self.assertIn(r"\bibitem{ev-001}", tex)
            self.assertIn("局限", tex)

            tables = sorted(path.name for path in (paper / "tables").glob("*.tex"))
            self.assertEqual(
                tables,
                [
                    "cases.tex",
                    "cells.tex",
                    "claims.tex",
                    "factors.tex",
                    "hypotheses.tex",
                    "issues.tex",
                ],
            )
            figures = sorted(path.name for path in (paper / "figures").glob("*"))
            self.assertIn("effects.pdf", figures)
            self.assertIn("cells.pdf", figures)

            checks = {check.id: check for check in result.checks}
            self.assertTrue(checks["WRITE-CLAIM-EVIDENCE"].ok)
            self.assertTrue(checks["WRITE-NUMBER-TRACE"].ok)
            self.assertTrue(checks["WRITE-CITATION"].ok)
            self.assertTrue(checks["WRITE-TABLE"].ok)
            self.assertTrue(checks["WRITE-FIGURE"].ok)

    def test_negative_result_is_not_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[-0.10, -0.11, -0.09, -0.12, -0.10])
            diag = DiagStage().run(_context(root))
            self.assertEqual(derive_verdict(diag.checks), "PASS")

            result = WriteStage().run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            checks = {check.id: check for check in result.checks}
            self.assertTrue(checks["WRITE-NEGATIVE"].ok)
            claims = [
                json.loads(line)
                for line in (root / "paper" / "claims.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertIn("未得到支持", claims[0]["text"])
            tex = (root / "paper" / "paper.tex").read_text(encoding="utf-8")
            self.assertIn("负结果", tex)

    def test_missing_analysis_fails_input_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.1, 0.11])

            result = WriteStage().run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "FAIL")
            check = next(item for item in result.checks if item.id == "WRITE-INPUT")
            self.assertFalse(check.ok)
            self.assertIn("analysis/stats.json", check.detail)

    def test_registry_switch(self) -> None:
        with mock.patch.dict(os.environ, {"SCIENTIST_WRITE_BACKEND": "rules"}, clear=False):
            self.assertIsInstance(build_registry(live=True)["WRITE"], WriteStage)
        with mock.patch.dict(os.environ, {"SCIENTIST_WRITE_BACKEND": "stub"}, clear=False):
            self.assertIsInstance(build_registry(live=True)["WRITE"], StubStage)

    def test_narrator_only_rewrites_prose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _add_evidence(root)
            DiagStage().run(_context(root))

            def narrator(payload):
                templates = dict(payload["templates"])
                templates["abstract"] += "（润色）"
                templates["intro"] += "（润色）"
                templates["related_work"] = templates.pop("related") + "（润色）"
                templates["analysis"] = "讨论：方法设计、数据与随机性都可能解释结果。"
                templates["limitations"] = (
                    "局限：数据与样本规模有限，结论不能外推，计算成本有限；"
                    "方法设计只覆盖单一模型。"
                )
                return templates

            result = WriteStage(use_narrator=True, narrator=narrator).run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            paper = root / "paper"
            final_tex = (paper / "paper.tex").read_text(encoding="utf-8")
            template_tex = (paper / "paper.template.tex").read_text(encoding="utf-8")
            self.assertIn("润色", final_tex)
            self.assertNotIn("润色", template_tex)

            narration = json.loads((paper / "narration.json").read_text(encoding="utf-8"))
            self.assertTrue(narration["used"])
            self.assertTrue(all(narration["sections"].values()))
            self.assertTrue(
                next(check for check in result.checks if check.id == "WRITE-NARRATION").ok
            )

            claims = [
                json.loads(line)
                for line in (paper / "claims.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertIn("得到支持", claims[0]["text"])
            # 结论文本没有被 narrator 改写；它保留在附录 claims 表中
            claims_table = (paper / "tables" / "claims.tex").read_text(encoding="utf-8")
            normalized = claims_table.replace("\\_", "_").replace("\\%", "%")
            self.assertIn(claims[0]["text"], normalized)

    def test_narrator_allows_new_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _add_evidence(root)
            DiagStage().run(_context(root))

            def narrator(payload):
                templates = dict(payload["templates"])
                templates["abstract"] = re.sub(r"\d+", "999", templates["abstract"])
                templates["related_work"] = templates.pop("related")
                templates["method"] += r" \cite{ev-001, ev-002}"
                return templates

            result = WriteStage(use_narrator=True, narrator=narrator).run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            paper = root / "paper"
            final_tex = (paper / "paper.tex").read_text(encoding="utf-8")
            template_tex = (paper / "paper.template.tex").read_text(encoding="utf-8")
            self.assertIn("999", final_tex)
            self.assertNotIn("999", template_tex)

            narration = json.loads((paper / "narration.json").read_text(encoding="utf-8"))
            self.assertTrue(narration["sections"]["abstract"])
            self.assertTrue(narration["sections"]["method"])
            self.assertNotIn("method", narration["rejected"])
            self.assertFalse(narration["numbers_verified"])

    def test_narrator_normalizes_escaped_citations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _add_evidence(root)
            DiagStage().run(_context(root))

            def narrator(payload):
                templates = dict(payload["templates"])
                templates["method"] += r" \cite\{ev-001\}"
                templates["intro"] = (
                    "引言：既有工作支持该方向。\x00cite\\{ev-002\\}。"
                    r"另有工作给出相反证据。\textbackslash{}cite\{ev-002\}。"
                )
                return templates

            result = WriteStage(use_narrator=True, narrator=narrator).run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            paper = root / "paper"
            final_tex = (paper / "paper.tex").read_text(encoding="utf-8")
            self.assertIn(r"\cite{ev-001}", final_tex)
            self.assertIn(r"\cite{ev-002}", final_tex)
            self.assertNotIn("\x00", final_tex)
            narration = json.loads((paper / "narration.json").read_text(encoding="utf-8"))
            self.assertTrue(narration["sections"]["intro"])
            self.assertTrue(narration["sections"]["method"])

    def test_narrator_unknown_citation_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _add_evidence(root)
            DiagStage().run(_context(root))

            def narrator(payload):
                templates = dict(payload["templates"])
                templates["related_work"] = templates.pop("related").replace(
                    r"\cite{ev-001}", r"\cite{ev-999}"
                )
                return templates

            result = WriteStage(use_narrator=True, narrator=narrator).run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            narration = json.loads(
                (root / "paper" / "narration.json").read_text(encoding="utf-8")
            )
            self.assertFalse(narration["sections"]["related"])
            self.assertIn("unknown citation", narration["rejected"]["related"])

    def test_narrator_failure_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            DiagStage().run(_context(root))

            def narrator(_payload):
                raise RuntimeError("llm unavailable")

            result = WriteStage(use_narrator=True, narrator=narrator).run(_context(root))

            self.assertEqual(derive_verdict(result.checks), "PASS")
            paper = root / "paper"
            self.assertEqual(
                (paper / "paper.tex").read_text(encoding="utf-8"),
                (paper / "paper.template.tex").read_text(encoding="utf-8"),
            )
            narration = json.loads((paper / "narration.json").read_text(encoding="utf-8"))
            self.assertFalse(narration["used"])
            self.assertIn("llm unavailable", narration["reason"])


if __name__ == "__main__":
    unittest.main()
