# -*- coding: utf-8 -*-
"""本地 Web 控制台：静态页、run API、创建/运行/校验、路径边界。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import read_json, write_json_atomic  # noqa: E402
from scientist_core.web.server import create_server  # noqa: E402

TASK_YAML = """\
task_id: web-test
question: Does a graph neural network improve node classification accuracy?
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 4
  max_wall_minutes: 5
  max_cost_usd: 0
  max_papers: 5
  max_reading_rounds: 0
  max_deep_reads: 0
  max_deep_read_rounds: 0
"""


class WebConsoleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = create_server(
            self.root / "runs",
            port=0,
            settings_path=self.root / "runtime.local.json",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def request(self, method: str, path: str, body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                raw = response.read()
                kind = response.headers.get_content_type()
                return response.status, raw, kind
        except urllib.error.HTTPError as error:
            raw = error.read()
            return error.code, raw, error.headers.get_content_type()

    def json_request(self, method: str, path: str, body=None):
        status, raw, _ = self.request(method, path, body)
        return status, json.loads(raw.decode("utf-8"))

    def create_run(self) -> str:
        status, payload = self.json_request("POST", "/api/runs", {"task_yaml": TASK_YAML})
        self.assertEqual(status, 201)
        return payload["run_id"]

    def wait_for_job(self, run_id: str, timeout: float = 8.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            status, detail = self.json_request("GET", f"/api/runs/{run_id}")
            self.assertEqual(status, 200)
            last = detail
            job = detail.get("job") or {}
            if job.get("status") in ("done", "error"):
                return detail
            time.sleep(0.05)
        self.fail(f"job did not finish: {last}")

    def test_static_and_empty_listing(self) -> None:
        status, raw, kind = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", kind)
        self.assertIn("AI Scientist", raw.decode("utf-8"))

        status, raw, kind = self.request("GET", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", kind)
        self.assertIn("renderSidebar", raw.decode("utf-8"))
        self.assertIn("openHumanReviewModal", raw.decode("utf-8"))

        status, payload = self.json_request("GET", "/api/runs")
        self.assertEqual(status, 200)
        self.assertEqual(payload["runs"], [])

        status, payload = self.json_request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(payload["workflow"], "research")
        self.assertIn("llm_configured", payload)

    def test_create_detail_file_and_boundaries(self) -> None:
        run_id = self.create_run()
        self.assertRegex(run_id, r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{3}$")

        status, listing = self.json_request("GET", "/api/runs")
        self.assertEqual(status, 200)
        self.assertEqual(listing["runs"][0]["run_id"], run_id)
        self.assertEqual(listing["runs"][0]["task_id"], "web-test")

        status, detail = self.json_request("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["task"]["task_id"], "web-test")
        self.assertIn("question", detail["task_yaml"])
        self.assertEqual(detail["state"]["stage"], "LIT")

        path = urllib.parse.urlencode({"path": "state.json"})
        status, payload = self.json_request("GET", f"/api/runs/{run_id}/file?{path}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "state.json")
        self.assertIn(run_id, payload["content"])

        bad = urllib.parse.urlencode({"path": "../../task.yaml"})
        status, payload = self.json_request("GET", f"/api/runs/{run_id}/file?{bad}")
        self.assertEqual(status, 400)
        self.assertIn("traversal", payload["error"])

        missing = urllib.parse.urlencode({"path": "nope.txt"})
        status, payload = self.json_request("GET", f"/api/runs/{run_id}/file?{missing}")
        self.assertEqual(status, 404)

    def test_analysis_payload_and_counts(self) -> None:
        run_id = self.create_run()
        run_dir = self.root / "runs" / run_id
        analysis = run_dir / "analysis"
        analysis.mkdir(parents=True, exist_ok=True)
        (analysis / "stats.json").write_text(
            json.dumps({"primary_metric": "macro_f1", "hypotheses": [{"id": "H1"}]}),
            encoding="utf-8",
        )
        (analysis / "issues.jsonl").write_text(
            json.dumps({"issue_id": "iss-001", "root_cause": "analysis"}) + "\n",
            encoding="utf-8",
        )
        (analysis / "cases.jsonl").write_text(
            json.dumps({"case_id": "case-001", "kind": "bad"}) + "\n",
            encoding="utf-8",
        )
        (analysis / "factors.jsonl").write_text(
            json.dumps({"factor_id": "fac-001", "status": "exploratory"}) + "\n",
            encoding="utf-8",
        )
        (analysis / "report.md").write_text("# Error Analysis Report\n", encoding="utf-8")

        status, detail = self.json_request("GET", f"/api/runs/{run_id}")

        self.assertEqual(status, 200)
        payload = detail["analysis"]
        self.assertTrue(payload["available"])
        self.assertEqual(payload["stats"]["primary_metric"], "macro_f1")
        self.assertEqual(len(payload["issues"]), 1)
        self.assertEqual(len(payload["cases"]), 1)
        self.assertEqual(len(payload["factors"]), 1)
        self.assertIn("Error Analysis", payload["report"])
        self.assertEqual(detail["metrics"]["issues"], 1)
        self.assertEqual(detail["metrics"]["cases"], 1)
        self.assertEqual(detail["metrics"]["factors"], 1)

    def test_analysis_missing_is_not_an_error(self) -> None:
        run_id = self.create_run()
        status, detail = self.json_request("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertFalse(detail["analysis"]["available"])
        self.assertEqual(detail["analysis"]["cases"], [])

    def test_settings_are_writable_and_redacted(self) -> None:
        import os

        keys = (
            "SCIENTIST_LLM_MODEL",
            "SCIENTIST_LLM_API_KEY",
            "SCIENTIST_LLM_TIMEOUT",
        )
        before = {key: os.environ.get(key) for key in keys}
        try:
            status, payload = self.json_request("GET", "/api/settings")
            self.assertEqual(status, 200)
            self.assertIn("SCIENTIST_LLM_MODEL", payload["specs"])
            self.assertNotIn("SCIENTIST_LLM_API_KEY", payload["settings"])

            status, payload = self.json_request(
                "POST",
                "/api/settings",
                {
                    "settings": {
                        "SCIENTIST_LLM_MODEL": "deepseek-flash",
                        "SCIENTIST_LLM_API_KEY": "secret-key",
                        "SCIENTIST_LLM_TIMEOUT": "120",
                    }
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload["settings"]["SCIENTIST_LLM_MODEL"], "deepseek-flash")
            self.assertNotIn("SCIENTIST_LLM_API_KEY", payload["settings"])
            self.assertTrue(payload["secrets"]["SCIENTIST_LLM_API_KEY"])

            status, config = self.json_request("GET", "/api/config")
            self.assertEqual(status, 200)
            self.assertEqual(config["model"], "deepseek-flash")
            self.assertTrue(config["llm_key_configured"])

            status, payload = self.json_request(
                "POST", "/api/settings", {"settings": {"SCIENTIST_LLM_TIMEOUT": "nope"}}
            )
            self.assertEqual(status, 400)

            status, payload = self.json_request(
                "POST", "/api/settings", {"settings": {"NOT_A_SETTING": "x"}}
            )
            self.assertEqual(status, 400)
        finally:
            for key, value in before.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_delete_run_and_running_conflict(self) -> None:
        run_id = self.create_run()
        self.server.app.jobs[run_id] = {"status": "running", "mode": "run", "events": []}

        status, payload = self.json_request("DELETE", f"/api/runs/{run_id}")
        self.assertEqual(status, 409)

        self.server.app.jobs[run_id]["status"] = "done"
        status, payload = self.json_request("DELETE", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["deleted"], run_id)

        status, listing = self.json_request("GET", "/api/runs")
        self.assertEqual(status, 200)
        self.assertFalse(any(run["run_id"] == run_id for run in listing["runs"]))

        status, payload = self.json_request("DELETE", f"/api/runs/{run_id}")
        self.assertEqual(status, 404)

    def test_invalid_task_and_unsafe_path(self) -> None:
        status, payload = self.json_request(
            "POST", "/api/runs", {"task_yaml": "task_id: bad\nquestion: short\n"}
        )
        self.assertEqual(status, 400)
        self.assertIn("required", payload["error"])

        status, payload = self.json_request(
            "POST", "/api/runs", {"task_path": "../../etc/passwd.yaml"}
        )
        self.assertEqual(status, 403)

    def test_run_offline_validate_and_conflict(self) -> None:
        run_id = self.create_run()

        status, payload = self.json_request(
            "POST", f"/api/runs/{run_id}/run", {"offline": True, "max_steps": 100}
        )
        self.assertEqual(status, 202)
        self.assertIn(payload["job"]["status"], ("running", "done"))

        detail = self.wait_for_job(run_id)
        self.assertEqual(detail["job"]["status"], "done")
        self.assertEqual(detail["state"]["status"], "DONE")
        self.assertEqual(len(detail["gates"]), 7)
        self.assertGreaterEqual(len(detail["job"]["events"]), 7)

        status, payload = self.json_request("POST", f"/api/runs/{run_id}/validate", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["counts"]["task"], 1)

        status, payload = self.json_request(
            "POST", f"/api/runs/{run_id}/run", {"offline": True}
        )
        self.assertEqual(status, 409)

        status, payload = self.json_request(
            "POST", f"/api/runs/{run_id}/resume", {"offline": True}
        )
        self.assertEqual(status, 409)

    def test_research_human_protocol_review_form_and_submit(self) -> None:
        """WAITING_HUMAN 返回协议问题，提交答案后按 research 流程继续。"""
        from scientist_core.contracts.loader import now_iso

        run_id = self.create_run()
        run_dir = self.root / "runs" / run_id
        state_path = run_dir / "state.json"
        state = read_json(state_path)
        state.update(
            stage="EXP",
            status="WAITING_HUMAN",
            workflow="research",
            scientific_protocol_version=1,
        )
        write_json_atomic(state_path, state)
        tree = {
            "schema_version": 1,
            "research_id": run_id,
            "research_question": "Does the protocol review form reach the researcher?",
            "status": "WAITING_HUMAN",
            "current_hypothesis_id": None,
            "hypotheses": [{
                "hypothesis_id": "H1",
                "claim": "The candidate improves the registered metric.",
                "status": "BLOCKED_PROTOCOL",
                "protocol_review": {
                    "reason": "步骤需要研究者确认",
                    "verdict": "HUMAN_REVIEW_REQUIRED",
                    "path": None,
                    "return_status": "QUEUED",
                    "kind": "experiment",
                    "needs_manual_resolution": True,
                    "issues": [{
                        "issue_id": "design_choice",
                        "field": "procedure",
                        "reason": "需要确认是否保留配对流程",
                        "action": "填写明确的人工决定",
                    }],
                },
            }],
            "nodes": [],
            "events": [],
            "budget": {"limits": {}, "cells_used": 0},
            "pending_protocol_review": {
                "hypothesis_ids": ["H1"],
                "reason": "候选 H1 的协议仍需人工复核",
            },
            "updated_at": now_iso(),
        }
        write_json_atomic(run_dir / "research" / "tree.json", tree)

        status, detail = self.json_request("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        human = detail["human_review"]
        self.assertTrue(human["required"])
        self.assertEqual(human["type"], "protocol_review")
        candidate = human["protocol_review"]["candidates"][0]
        self.assertEqual(candidate["hypothesis_id"], "H1")
        self.assertEqual(candidate["questions"][0]["issue_id"], "design_choice")
        self.assertTrue(candidate["questions"][0]["required"])

        status, payload = self.json_request(
            "POST",
            f"/api/runs/{run_id}/resume",
            {
                "offline": True,
                "max_steps": 100,
                "protocol_answers": {
                    "H1": {"decision": "continue",
                           "fields": {"design_choice": {"value": "保留配对流程", "source": "user"}}}
                },
            },
        )
        self.assertEqual(status, 202)
        submitted = read_json(run_dir / "research" / "tree.json")
        h1 = submitted["hypotheses"][0]
        self.assertEqual(h1["protocol_review"]["human_submission"]["answers"]["design_choice"]["value"],
                         "保留配对流程")
        self.assertNotIn("pending_protocol_review", submitted)
        detail = self.wait_for_job(run_id)
        self.assertEqual(detail["job"]["status"], "done")
        self.assertEqual(detail["state"]["status"], "DONE")

    def test_research_analysis_and_budget_payload(self) -> None:
        """研究布局的 analysis 与 research 账本可被 Web 控制台读取。"""
        run_id = self.create_run()
        run_dir = self.root / "runs" / run_id
        state_path = run_dir / "state.json"
        state = read_json(state_path)
        state["workflow"] = "research"
        write_json_atomic(state_path, state)
        analysis_dir = run_dir / "experiment" / "runs" / f"{run_id}-EXP001-H1-R01" / "analysis" / "error_analysis"
        analysis_dir.mkdir(parents=True)
        write_json_atomic(analysis_dir / "analysis.json", {
            "run_id": f"{run_id}-EXP001-H1-R01", "experiment_id": "EXP001-H1",
            "hypothesis_id": "H1", "findings": [{"finding_id": "iss-001", "description": "verified finding"}],
            "limitations": ["limited scope"],
        })
        write_json_atomic(analysis_dir / "stats.json", {
            "primary_metric": "macro_f1", "experiment_kind": "PILOT", "seed_count": 1,
            "metrics": {"macro_f1": {"baseline": {"mean": 0.7}, "candidate": {"mean": 0.8},
                                     "paired_delta": {"mean": 0.1}, "ci95": [0.05, 0.15], "p_adjusted": 0.01}},
            "analysis_plan": {"analysis_unit": "paired_seed", "test": "paired_t_test"},
        })
        (analysis_dir / "cases.jsonl").write_text(json.dumps({"case_id": "case-001", "kind": "bad"}) + "\n", encoding="utf-8")
        (analysis_dir / "factors.jsonl").write_text(json.dumps({"factor_id": "fac-001"}) + "\n", encoding="utf-8")
        write_json_atomic(run_dir / "research" / "llm_budget.json", {"calls": 7, "cost_usd": 1.25})
        write_json_atomic(run_dir / "research" / "budget_amendments.json", {
            "schema_version": 1, "task_sha256": read_json(state_path)["task_sha1"],
            "additional_wall_minutes": 5.0, "additional_cost_usd": 0.5, "additional_experiment_cells": 2,
            "approved_by": "CLI_USER", "recorded_at": "2026-12-21T00:00:00Z",
        })
        write_json_atomic(run_dir / "research" / "tree.json", {
            "schema_version": 1, "research_id": run_id, "research_question": "research question",
            "status": "RESEARCHING", "current_hypothesis_id": None, "hypotheses": [], "nodes": [],
            "budget": {"cells_used": 3, "limits": {}}, "events": ["2026-12-21T00:00:00Z"],
            "updated_at": "2026-12-21T00:00:00Z",
        })

        status, detail = self.json_request("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        analysis = detail["analysis"]
        self.assertTrue(analysis["available"])
        self.assertEqual(len(analysis["experiments"]), 1)
        experiment = analysis["experiments"][0]
        self.assertEqual(experiment["experiment_id"], "EXP001-H1")
        self.assertIn("macro_f1", experiment["metrics"])
        self.assertEqual(experiment["findings"][0]["finding_id"], "iss-001")
        self.assertEqual(len(analysis["cases"]), 1)
        self.assertEqual(detail["budget"]["used"]["llm_calls"], 7)
        self.assertEqual(detail["budget"]["used"]["experiment_cells"], 3)
        self.assertEqual(detail["budget"]["effective"]["max_wall_minutes"], 10.0)
        self.assertEqual(detail["budget"]["effective"]["max_cost_usd"], 0.5)

    def test_resume_from_waiting_human(self) -> None:
        run_id = self.create_run()
        state_path = self.root / "runs" / run_id / "state.json"
        state = read_json(state_path)
        state["status"] = "WAITING_HUMAN"
        write_json_atomic(state_path, state)

        status, payload = self.json_request(
            "POST", f"/api/runs/{run_id}/resume", {"offline": True, "max_steps": 100}
        )
        self.assertEqual(status, 202)
        self.assertIn(payload["job"]["status"], ("running", "done"))

        detail = self.wait_for_job(run_id)
        self.assertEqual(detail["job"]["status"], "done")
        self.assertEqual(detail["state"]["status"], "DONE")
        events = [event.get("stage") for event in detail["job"]["events"]]
        self.assertIn("LIT", events)
        self.assertIn("MEM", events)


if __name__ == "__main__":
    unittest.main()
