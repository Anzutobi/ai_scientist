"""共享 LLM 调用账户的硬预算和模型身份检查。"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import tempfile
from urllib.error import HTTPError
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import llm
from scientist_core.research.budget import (BudgetError, BudgetExhausted, CallRetryExhausted,
                                            MAX_CALL_RETRIES, ResearchChat, effective_task)
from scientist_core.contracts.loader import now_iso, sha256_file, write_json_atomic


def make_run(root: Path, *, no_paid: bool = False, calls: int = 1, max_cost: float = .25):
    """写入满足 task/run 核心契约的隔离配置。"""
    run = root / "run-001"
    (run / "research").mkdir(parents=True)
    task = {
        "task_id": "budget-test-001", "question": "Test a bounded research question.",
        "domain": "machine-learning", "deliverables": ["plan"],
        "constraints": {"no_paid_apis": no_paid, "must_use_local_model": False},
        "budget": {"max_llm_calls": calls, "max_wall_minutes": 60,
                   "max_cost_usd": max_cost, "max_reading_rounds": 0,
                   "max_deep_reads": 0, "max_deep_read_rounds": 0, "max_papers": 5},
        "model": {"id": "shared-model"},
    }
    (run / "task.yaml").write_text(yaml.safe_dump(task), encoding="utf-8")
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    (run / "state.json").write_text('{"created_at":"' + stamp + '"}', encoding="utf-8")
    return run


class ResearchBudgetTests(unittest.TestCase):
    """确保所有 Planner/Worker 模式都经过同一预算门禁。"""

    def setUp(self):
        """测试只读取用例提供的环境变量，与本地模型配置隔离。"""
        project_env = patch.object(llm, "_load_project_env")
        project_env.start()
        self.addCleanup(project_env.stop)

    def test_user_budget_amendment_preserves_frozen_task_snapshot(self):
        """恢复时追加预算只改变运行时额度，不覆盖原始 task.yaml。"""
        with tempfile.TemporaryDirectory() as temporary:
            run = make_run(Path(temporary), max_cost=0.25)
            original = (run / "task.yaml").read_text(encoding="utf-8")
            write_json_atomic(run / "research/budget_amendments.json", {
                "schema_version": 1, "task_sha256": sha256_file(run / "task.yaml"),
                "additional_wall_minutes": 15.0, "additional_cost_usd": 0.5,
                "additional_experiment_cells": 6,
                "approved_by": "CLI_USER", "recorded_at": now_iso(),
            })
            effective = effective_task(run)
            self.assertEqual(effective["budget"]["max_wall_minutes"], 75)
            self.assertEqual(effective["budget"]["max_cost_usd"], 0.75)
            self.assertEqual(effective["budget"]["max_experiment_cells"], 30)
            self.assertEqual((run / "task.yaml").read_text(encoding="utf-8"), original)

    def test_remote_endpoint_requires_bearer_key_and_https(self):
        """不因默认 API key 留空而回退至意外的明文远程请求。"""
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            run = make_run(Path(temporary))
            os.environ.update({
                "SCIENTIST_LLM_BASE_URL": "https://api.example/v1",
                "SCIENTIST_LLM_MODEL": "deepseek-chat",
            })
            with self.assertRaises(BudgetError):
                ResearchChat(run)
            os.environ.update({
                "SCIENTIST_LLM_BASE_URL": "http://api.example/v1",
                "SCIENTIST_LLM_API_KEY": "test-key",
            })
            with self.assertRaises(BudgetError):
                ResearchChat(run)

    def test_shared_call_counts_calls_without_enforcing_legacy_limit(self):
        """旧调用上限仍可读，模型账本跨回调累积调用次数。"""
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            run = make_run(Path(temporary), calls=1)
            os.environ.update({
                "SCIENTIST_LLM_BASE_URL": "http://127.0.0.1:8080/v1",
                "SCIENTIST_LLM_MODEL": "local-test",
            })
            client = ResearchChat(run)
            with patch.object(llm, "chat_json_with_usage",
                              return_value=({"hypothesis_id": "H1"}, {"prompt_tokens": 20, "completion_tokens": 5})):
                self.assertEqual(client([{"role": "system", "content": "planner"}])["hypothesis_id"], "H1")
                self.assertEqual(ResearchChat(run).path, client.path)
                self.assertEqual(ResearchChat(run)([{"role": "system", "content": "worker"}])["hypothesis_id"], "H1")
            book = __import__("json").loads(client.path.read_text(encoding="utf-8"))
            self.assertEqual(book["calls"], 2)
            self.assertEqual(book["cost_usd"], 0.0)

    def test_remote_request_cannot_exceed_cost_budget(self):
        """模型请求的预留费用超过余额时不会调用远程端点。"""
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {
            "SCIENTIST_LLM_BASE_URL": "https://api.example/v1",
            "SCIENTIST_LLM_MODEL": "test-model", "SCIENTIST_LLM_API_KEY": "test-key",
            "SCIENTIST_LLM_INPUT_USD_PER_MILLION": "1",
            "SCIENTIST_LLM_OUTPUT_USD_PER_MILLION": "1",
        }, clear=True):
            client = ResearchChat(make_run(Path(temporary), max_cost=.0001))
            with patch.object(llm, "chat_json_with_usage") as chat:
                with self.assertRaisesRegex(BudgetExhausted, "费用预算不足"):
                    client([{"role": "system", "content": "planner"}])
                chat.assert_not_called()

    def test_one_model_request_stops_after_five_retries_with_condition(self):
        """六次失败包含首次请求和五次重试，并保留失败条件。"""
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {
            "SCIENTIST_LLM_BASE_URL": "http://127.0.0.1:8080/v1",
            "SCIENTIST_LLM_MODEL": "local-test",
        }, clear=True):
            client = ResearchChat(make_run(Path(temporary), calls=1))
            with patch.object(llm, "chat_json_with_usage", side_effect=llm.LLMError("service unavailable")) as chat, \
                    patch("scientist_core.research.budget.time.sleep"):
                with self.assertRaisesRegex(CallRetryExhausted, "最后失败条件：网络或响应格式异常"):
                    client([{"role": "system", "content": "same request"}])
                self.assertEqual(chat.call_count, MAX_CALL_RETRIES + 1)
                with self.assertRaisesRegex(CallRetryExhausted, "五次重试"):
                    client([{"role": "system", "content": "same request"}])
                self.assertEqual(chat.call_count, MAX_CALL_RETRIES + 1)

    def test_non_retryable_http_error_stops_without_replaying_request(self):
        """HTTP 400 是请求条件错误，记录后不对相同内容重复付费调用。"""
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {
            "SCIENTIST_LLM_BASE_URL": "https://api.example/v1",
            "SCIENTIST_LLM_MODEL": "test-model", "SCIENTIST_LLM_API_KEY": "test-key",
            "SCIENTIST_LLM_INPUT_USD_PER_MILLION": "1",
            "SCIENTIST_LLM_OUTPUT_USD_PER_MILLION": "1",
        }, clear=True):
            client = ResearchChat(make_run(Path(temporary)))
            http_error = HTTPError("https://api.example/v1", 400, "Bad Request", {}, None)
            model_error = llm.LLMError("HTTP 400")
            model_error.__cause__ = http_error
            with patch.object(llm, "chat_json_with_usage", side_effect=model_error) as chat:
                messages = [{"role": "system", "content": "bad request"}]
                with self.assertRaisesRegex(CallRetryExhausted, "不可重试错误.*HTTP 400"):
                    client(messages)
                with self.assertRaisesRegex(CallRetryExhausted, "不可重试错误.*HTTP 400"):
                    client(messages)
                self.assertEqual(chat.call_count, 1)


if __name__ == "__main__":
    unittest.main()
