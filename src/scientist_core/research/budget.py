"""在调用模型前持久化预留，进程中断时仍计入预算。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from ..capabilities import llm
from ..contracts.loader import load_task, read_json, write_json_atomic


class BudgetError(RuntimeError):
    """当前剩余额度无法执行下一次操作。"""


class BudgetExhausted(BudgetError):
    """研究预算已不足，停止调度新工作。"""


def remaining_seconds(state: dict, task: dict) -> float:
    """以研究创建时间为基准计算剩余墙钟时间。"""
    start = datetime.fromisoformat(state["created_at"].replace("Z", "+00:00"))
    elapsed = (datetime.now(timezone.utc) - start).total_seconds()
    return max(0.0, task["budget"]["max_wall_minutes"] * 60 - elapsed)


class ResearchChat:
    """向 Planner 和 LIT 提供使用同一持久化额度的 JSON 模型调用。"""

    def __init__(self, run_dir: Path) -> None:
        """读取冻结任务和模型设置，校验远程调用费用参数。"""
        self.run_dir = run_dir
        self.task = load_task(run_dir / "task.yaml")
        self.config = llm.config_from_env()
        self.path = run_dir / "research" / "llm_budget.json"
        if not llm.is_configured(self.config):
            raise BudgetError("请配置 SCIENTIST_LLM_BASE_URL、SCIENTIST_LLM_MODEL 和远程 API key")
        address = urlsplit(self.config.base_url)
        if address.scheme not in {"http", "https"} or not address.hostname:
            raise BudgetError("模型端点须为 HTTP 或 HTTPS 地址")
        if not math.isfinite(self.config.timeout) or self.config.timeout <= 0 or self.config.max_tokens <= 0:
            raise BudgetError("模型超时和输出 token 上限必须为正数")
        self.local = address.hostname in {"localhost", "127.0.0.1", "::1"}
        hard = self.task.get("constraints", {})
        if not self.local and (address.scheme != "https" or not self.config.api_key):
            raise BudgetError("远程模型需要 HTTPS 地址和 API key")
        if not self.local and (hard.get("must_use_local_model") or hard.get("no_paid_apis")):
            raise BudgetError("任务约束要求本地模型或禁用付费 API")
        if self.task.get("model", {}).get("allowed") and self.config.model not in self.task["model"]["allowed"]:
            raise BudgetError("所选模型不在任务允许列表中")
        self.rates = (0.0, 0.0) if self.local else (
            self._rate("SCIENTIST_LLM_INPUT_USD_PER_MILLION"),
            self._rate("SCIENTIST_LLM_OUTPUT_USD_PER_MILLION"),
        )

    def __call__(self, messages: list[dict]) -> dict:
        """先扣调用额度并预留费用，成功后按服务端用量结算。"""
        return self.request(messages, max_tokens=4096)

    def request(self, messages: list[dict], timeout: float | None = None, *, max_tokens: int | None = None) -> dict:
        """执行共享模型调用，可进一步限定单次实验剩余时间。"""
        budget = self.task["budget"]
        state = read_json(self.run_dir / "state.json")
        seconds = remaining_seconds(state, self.task)
        if seconds <= 0:
            raise BudgetExhausted("研究时间预算已耗尽")
        request_timeout = min(seconds, self.config.timeout, timeout if timeout is not None else seconds)
        if request_timeout <= 0:
            raise BudgetError("模型调用时间预算已耗尽")
        book = read_json(self.path) if self.path.exists() else {"calls": 0, "cost_usd": 0.0}
        input_bound = len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) * 2 + 1024
        output_limit = min(self.config.max_tokens, max_tokens) if max_tokens is not None else self.config.max_tokens
        reserve = self._cost(input_bound, output_limit)
        if book["calls"] >= budget["max_llm_calls"] or book["cost_usd"] + reserve > budget["max_cost_usd"]:
            raise BudgetExhausted("模型调用次数或费用预算不足")
        book["calls"] += 1
        book["cost_usd"] += reserve
        write_json_atomic(self.path, book)
        try:
            reply, usage = llm.chat_json_with_usage(messages, replace(self.config, timeout=request_timeout, max_tokens=output_limit))
        except llm.LLMError as exc:
            cause = exc.__cause__
            if isinstance(cause, HTTPError):
                reason = f"HTTP {cause.code}"
            elif isinstance(cause, TimeoutError):
                reason = "请求超时"
            elif str(exc).startswith("LLM returned empty content"):
                reason = "模型返回空内容，可能达到输出 token 上限"
            elif str(exc).startswith("LLM did not return valid JSON"):
                reason = "模型返回的内容不符合 JSON 契约"
            else:
                reason = "网络或响应格式异常"
            raise BudgetError(f"模型调用失败（{reason}），请核对端点配置和模型服务状态") from exc
        if usage["prompt_tokens"] and usage["completion_tokens"]:
            actual = self._cost(usage["prompt_tokens"], usage["completion_tokens"])
            book["cost_usd"] = max(0.0, book["cost_usd"] - reserve + actual)
            write_json_atomic(self.path, book)
            if book["cost_usd"] > budget["max_cost_usd"]:
                raise BudgetExhausted("供应商报告的实际用量超过费用预算，已停止后续调用")
        return reply

    def _cost(self, input_tokens: int, output_tokens: int) -> float:
        """按保守单价估算一次调用费用。"""
        return (input_tokens * self.rates[0] + output_tokens * self.rates[1]) / 1_000_000

    @staticmethod
    def _rate(name: str) -> float:
        """要求操作者填写远程端点的最高适用单价。"""
        try:
            rate = float(os.environ.get(name, ""))
        except ValueError:
            rate = 0.0
        if not math.isfinite(rate) or rate <= 0:
            raise BudgetError(f"请在 .env 设置有效的 {name}")
        return rate
