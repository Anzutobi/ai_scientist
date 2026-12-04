from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class DecisionAction(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUEST_CHANGE = "REQUEST_CHANGE"
    QUARANTINE = "QUARANTINE"


class ArtifactState(str, Enum):
    STAGED = "STAGED"
    APPROVED = "APPROVED"
    QUARANTINED = "QUARANTINED"
    REVOKED = "REVOKED"


class ExperimentState(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    PAUSED = "PAUSED"


class ChangeRequestState(str, Enum):
    PENDING = "PENDING"


@dataclass(frozen=True)
class Decision:
    action: DecisionAction
    rule_id: str
    reason: str

    def to_dict(self) -> dict:
        """把枚举决策转换成可写入日志和返回给 Worker 的普通字典。"""
        return {"action": self.action.value, "rule_id": self.rule_id, "reason": self.reason}


@dataclass(frozen=True)
class Event:
    event_id: str
    run_id: str
    event_type: str
    agent_id: str
    tool_name: str
    arguments: dict[str, Any]
    protocol_version: int

    @classmethod
    def from_request(cls, request: dict, *, run_id: str, event_id: str) -> "Event":
        """校验一次工具请求的固定字段，并由控制器注入 run_id/event_id。"""
        fields = {"event_type", "agent_id", "tool_name", "arguments", "protocol_version"}
        if not isinstance(request, dict) or set(request) != fields:
            raise ValueError("Request must contain exactly the five documented fields; run identity is server-owned.")
        if any(not isinstance(request[k], str) for k in ("event_type", "agent_id", "tool_name")):
            raise ValueError("Event type, agent and tool must be strings.")
        if not isinstance(request["arguments"], dict) or type(request["protocol_version"]) is not int:
            raise ValueError("Arguments must be an object and protocol_version an integer.")
        return cls(event_id=event_id, run_id=run_id, **request)

    def to_dict(self) -> dict:
        """把不可变事件对象转换为审计日志使用的字典。"""
        return asdict(self)
