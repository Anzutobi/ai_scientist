"""在调用模型前持久化预留，进程中断时仍计入预算。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

from ..capabilities import llm
from ..contracts.loader import ContractError, load_task, read_json, sha256_file, validate_artifact, write_json_atomic


class BudgetError(RuntimeError):
    """当前剩余额度无法执行下一次操作。"""


class BudgetExhausted(BudgetError):
    """研究预算已不足，停止调度新工作。"""


class CallRetryExhausted(BudgetError):
    """同一模型请求连续失败，当前研究方向无法在现有条件下继续。"""


MAX_CALL_RETRIES = 5
RETRYABLE_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}
BUDGET_AMENDMENTS = "research/budget_amendments.json"
INVALID_JSON_REASON = "模型返回内容不符合 JSON 契约"


def effective_task(run_dir: Path, task: dict | None = None) -> dict:
    """在原任务快照不变的前提下应用用户显式确认的追加预算。"""
    base = task or load_task(Path(run_dir) / "task.yaml")
    effective = json.loads(json.dumps(base))
    path = Path(run_dir) / BUDGET_AMENDMENTS
    if not path.is_file():
        return effective
    amendment = read_json(path)
    validate_artifact("budget_amendment", amendment, source=BUDGET_AMENDMENTS)
    if amendment.get("task_sha256") != sha256_file(Path(run_dir) / "task.yaml"):
        raise ContractError("预算补充记录绑定的冻结任务文件已改变")
    effective["budget"]["max_wall_minutes"] += amendment["additional_wall_minutes"]
    effective["budget"]["max_cost_usd"] += amendment["additional_cost_usd"]
    effective["budget"]["max_experiment_cells"] = (
        effective["budget"].get("max_experiment_cells", 24) + amendment["additional_experiment_cells"]
    )
    return effective


def remaining_seconds(state: dict, task: dict) -> float:
    """只计算研究实际运行时间，不把等待人工或预算恢复的时间算入。"""
    elapsed = active_wall_seconds(state)
    return max(0.0, task["budget"]["max_wall_minutes"] * 60 - elapsed)


def active_wall_seconds(state: dict) -> float:
    """根据暂停记录累计运行时长，供研究调度和全局预算门禁共用。"""
    start = datetime.fromisoformat(state["created_at"].replace("Z", "+00:00"))
    previous = None
    paused = 0.0
    end = datetime.now(timezone.utc)
    for event in state.get("history", []):
        at = datetime.fromisoformat(event["at"].replace("Z", "+00:00"))
        if event["event"] == "HUMAN" and previous and previous["event"] in {
                "FAIL", "WAITING_BUDGET", "WAITING_HUMAN"}:
            # 连续 FAIL 可能是自动重试；只有人工恢复前的最后一条才标志暂停。
            since = datetime.fromisoformat(previous["at"].replace("Z", "+00:00"))
            paused += max(0.0, (at - since).total_seconds())
        previous = event
    if previous and (state.get("status") in {"WAITING_HUMAN", "DONE", "ABORTED"}
                     or previous["event"] in {"WAITING_BUDGET", "DONE", "ABORT"}):
        end = datetime.fromisoformat(previous["at"].replace("Z", "+00:00"))
    return max(0.0, (end - start).total_seconds() - paused)


class ResearchChat:
    """向 Planner 和 LIT 提供使用同一持久化额度的 JSON 模型调用。"""

    def __init__(self, run_dir: Path) -> None:
        """读取冻结任务和模型设置，校验远程调用费用参数。"""
        self.run_dir = run_dir
        self.task = effective_task(run_dir, load_task(run_dir / "task.yaml"))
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
        """记录调用并预留费用，成功后按服务端用量结算。"""
        return self.request(messages, max_tokens=4096)

    def request(self, messages: list[dict], timeout: float | None = None, *, max_tokens: int | None = None) -> dict:
        """执行模型请求，最多重试五次并持久化失败次数及费用预留。"""
        budget = self.task["budget"]
        book = read_json(self.path) if self.path.exists() else {"calls": 0, "cost_usd": 0.0}
        output_limit = min(self.config.max_tokens, max_tokens) if max_tokens is not None else self.config.max_tokens
        request_key = hashlib.sha256(json.dumps(
            {"messages": messages, "max_tokens": output_limit}, ensure_ascii=False,
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        failed_requests = book.setdefault("failed_requests", {})
        failure_record = failed_requests.get(request_key, 0)
        output_limit_raised = False
        if isinstance(failure_record, dict):
            failed_attempts = int(failure_record.get("attempts", 0))
            last_failure = failure_record.get("last_failure", "未知模型服务错误")
            terminal_failure = bool(failure_record.get("terminal"))
            output_limit_raised = bool(failure_record.get("output_limit_raised"))
            if output_limit_raised:
                output_limit = min(self.config.max_tokens, int(failure_record["max_tokens"]))
            elif (failed_attempts > MAX_CALL_RETRIES and "output_limit_raised" not in failure_record
                  and not terminal_failure and last_failure == INVALID_JSON_REASON
                  and output_limit < self.config.max_tokens):
                # 旧账本的同额度重试已经用尽，恢复时只尝试一次更高额度。
                output_limit = min(self.config.max_tokens, output_limit * 2)
                output_limit_raised = True
                failed_attempts = MAX_CALL_RETRIES
        else:
            failed_attempts = int(failure_record)
            last_failure = "模型请求在之前的运行中连续失败"
            terminal_failure = False
        if terminal_failure:
            raise self._retry_exhausted(last_failure, terminal=True)
        if failed_attempts > MAX_CALL_RETRIES:
            raise self._retry_exhausted(last_failure)
        input_bound = len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) * 2 + 1024

        while failed_attempts <= MAX_CALL_RETRIES:
            state = read_json(self.run_dir / "state.json")
            seconds = remaining_seconds(state, self.task)
            if seconds <= 0:
                raise BudgetExhausted("研究时间预算已耗尽")
            request_timeout = min(seconds, self.config.timeout, timeout if timeout is not None else seconds)
            if request_timeout <= 0:
                raise BudgetError("模型调用时间预算已耗尽")
            reserve = self._cost(input_bound, output_limit)
            if book["cost_usd"] + reserve > budget["max_cost_usd"]:
                shortfall = book["cost_usd"] + reserve - budget["max_cost_usd"]
                raise BudgetExhausted(f"剩余 API 费用预算不足以预留下一次模型请求，缺口 {shortfall:.8f} 美元"
                                      f"（输入上界 {input_bound}、输出上限 {output_limit} token）")
            book["calls"] += 1
            book["cost_usd"] += reserve
            write_json_atomic(self.path, book)
            try:
                reply, usage = llm.chat_json_with_usage(
                    messages, replace(self.config, timeout=request_timeout, max_tokens=output_limit)
                )
            except llm.LLMError as exc:
                failed_attempts += 1
                last_failure = self._failure_reason(exc)
                terminal_failure = not self._is_retryable(exc)
                if (failed_attempts <= MAX_CALL_RETRIES and not output_limit_raised
                        and last_failure == INVALID_JSON_REASON and output_limit < self.config.max_tokens):
                    output_limit = min(self.config.max_tokens, output_limit * 2)
                    output_limit_raised = True
                failed_requests[request_key] = {
                    "attempts": failed_attempts, "last_failure": last_failure,
                    "terminal": terminal_failure, "output_limit_raised": output_limit_raised,
                    "max_tokens": output_limit,
                }
                write_json_atomic(self.path, book)
                if terminal_failure:
                    raise self._retry_exhausted(last_failure, terminal=True) from exc
                if failed_attempts > MAX_CALL_RETRIES:
                    raise self._retry_exhausted(last_failure) from exc
                time.sleep(min(0.25 * (2 ** (failed_attempts - 1)), 2.0))
                continue

            failed_requests.pop(request_key, None)
            if usage["prompt_tokens"] and usage["completion_tokens"]:
                actual = self._cost(usage["prompt_tokens"], usage["completion_tokens"])
                book["cost_usd"] = max(0.0, book["cost_usd"] - reserve + actual)
                if book["cost_usd"] > budget["max_cost_usd"]:
                    write_json_atomic(self.path, book)
                    shortfall = book["cost_usd"] - budget["max_cost_usd"] + reserve
                    raise BudgetExhausted(f"供应商报告的实际用量超过费用预算，下一同规模请求缺口 {shortfall:.8f} 美元")
            write_json_atomic(self.path, book)
            return reply
        raise self._retry_exhausted(last_failure)

    @staticmethod
    def _retry_exhausted(reason: str, *, terminal: bool = False) -> CallRetryExhausted:
        """保留导致请求不可继续的服务条件。"""
        if terminal:
            return CallRetryExhausted(
                f"模型服务返回不可重试错误；当前方向受服务条件限制，最后失败条件：{reason}"
            )
        return CallRetryExhausted(
            f"同一模型请求连续失败六次，已用完五次重试；"
            f"当前方向受模型服务条件限制，最后失败条件：{reason}"
        )

    @staticmethod
    def _is_retryable(error: llm.LLMError) -> bool:
        """只对可恢复的网络、限流和服务端状态自动重试。"""
        cause = error.__cause__
        if isinstance(cause, HTTPError):
            return cause.code in RETRYABLE_HTTP_STATUSES
        return True

    @staticmethod
    def _failure_reason(error: llm.LLMError) -> str:
        """把底层服务异常压缩成可写入研究记录的条件说明。"""
        cause = error.__cause__
        if isinstance(cause, HTTPError):
            return f"HTTP {cause.code}"
        if isinstance(cause, TimeoutError):
            return "请求超时"
        if str(error).startswith("LLM returned empty content"):
            return "模型返回空内容，可能达到输出 token 上限"
        if "did not return valid JSON" in str(error) or "JSON was truncated" in str(error):
            return INVALID_JSON_REASON
        return "网络或响应格式异常"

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
