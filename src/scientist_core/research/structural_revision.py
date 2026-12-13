"""识别当前协议修订通道无法表达的结构性修改，并及时升级人工。

修订通道（Planner 重写草案 → Reviewer 复核）只能修改已有实验臂的字段与步骤。
评审要求新增/删除实验臂、或为不存在的实验臂补步骤时，Planner 无论如何重写都
无法满足；继续退修只会耗尽轮次。本模块把这类要求识别为"结构能力缺口"，
交由 Manager 直接标记人工复核，而不是进入退修循环。

Stage 0 只做识别和升级，不执行结构修改；结构化修改由后续 ProtocolPatch 负责。
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping

ARM_NOUN = r"(?:arm|group|condition|对照臂|对照组|实验臂|实验组|第三臂|第三组)"
STEP_NOUN = r"(?:step|steps|步骤)"
ADD_VERB = r"(?:add|introduce|include|create|新增|添加|增加|补充|加入)"
REMOVE_VERB = r"(?:remove|drop|delete|删除|去掉|移除|删掉)"
REPLACE_VERB = r"(?:replace|rename|改成|替换为)"
ALTERNATIVE = re.compile(r"\balternatively\b|\bor\s+explicitly\b|\bor\s+state\b|\bor\s+change\b"
                         r"|或者|或改为|或将|也可以|替代方案|或明确|或直接", re.IGNORECASE)

ADD_ARM = re.compile(ADD_VERB + r"[^。.;\n]{0,40}?" + ARM_NOUN, re.IGNORECASE)
ADD_STEP = re.compile(ADD_VERB + r"[^。.;\n]{0,40}?" + STEP_NOUN, re.IGNORECASE)
REMOVE_ARM = re.compile(REMOVE_VERB + r"[^。.;\n]{0,40}?" + ARM_NOUN, re.IGNORECASE)
REMOVE_STEP = re.compile(REMOVE_VERB + r"[^。.;\n]{0,40}?" + STEP_NOUN, re.IGNORECASE)
REPLACE_ARM = re.compile(REPLACE_VERB + r"[^。.;\n]{0,30}?" + ARM_NOUN, re.IGNORECASE)

ARM_TOKEN = re.compile(r"\b(baseline|candidate|control)\b|对照臂|对照组", re.IGNORECASE)
ARM_ALIASES = {"对照组": "control", "对照臂": "control"}


def _request_text(issue: Mapping) -> str:
    """只合并“要求做什么”的字段；reason 里的泛称不足以定位实验臂。"""
    text = " ".join(str(issue.get(key, "")) for key in ("action", "revision_example")).strip()
    return text or str(issue.get("reason", ""))


def _operation(text: str) -> str | None:
    """按"动作 + 对象"判断是结构操作还是步骤/字段修改。"""
    if ADD_STEP.search(text):
        return "add_step"
    if ADD_ARM.search(text):
        return "add_arm"
    if REMOVE_STEP.search(text):
        return "remove_step"
    if REMOVE_ARM.search(text):
        return "remove_arm"
    if REPLACE_ARM.search(text):
        return "replace_arm"
    return None


def _target_arms(issue: Mapping, text: str) -> set[str]:
    """提取意见指向的实验臂；没有具体臂名时不猜测。"""
    tokens = {match.group(1).casefold() for match in ARM_TOKEN.finditer(str(issue.get("field", "")))
              if match.group(1)}
    for alias, canonical in ARM_ALIASES.items():
        if alias in str(issue.get("field", "")) or alias in text:
            tokens.add(canonical)
    for match in ARM_TOKEN.finditer(text):
        if match.group(1):
            tokens.add(match.group(1).casefold())
    return tokens


def _registered_methods(hypothesis: Mapping) -> set[str]:
    """候选假设中已登记、可供对照臂使用的方法名。"""
    return {str(name) for name in (*hypothesis.get("baseline_candidates", []),
                                   *hypothesis.get("method_candidates", []))}


def unsupported_operations(draft: Mapping, issues: Iterable[Mapping],
                           hypothesis: Mapping) -> list[dict]:
    """返回当前修订通道无法表达的阻断性修改；空列表表示可以继续自动修订。

    只有阻断性问题（severity=blocking 或未标注）参与判断。带明确替代方案的
    意见（例如"新增对照臂，或明确由基线承担对照"）交给 Planner 走替代路径，
    不在这里升级，避免把本来可以自动完成的修订挡成人工。
    """
    procedure = draft.get("experimental_procedure") if isinstance(draft, Mapping) else None
    arms = set(procedure) if isinstance(procedure, Mapping) else set()
    if isinstance(draft, Mapping) and draft.get("control_ref"):
        arms.add("control")
    registered = _registered_methods(hypothesis)
    problems = []
    for issue in issues:
        if not isinstance(issue, Mapping) or issue.get("severity") == "warning":
            continue
        request = _request_text(issue)
        operation = _operation(request)
        if operation is None:
            continue
        issue_id = str(issue.get("issue_id") or issue.get("category") or "issue")
        if operation in {"add_arm", "remove_arm", "replace_arm"}:
            if ALTERNATIVE.search(str(issue.get("action", ""))):
                continue
            problems.append({
                "issue_id": issue_id, "operation": operation, "target": "procedure",
                "reason": "当前修订通道只能修改已有实验臂的字段与步骤，不能新增、删除或替换实验臂",
                **({"registered_methods": sorted(registered)} if registered else {}),
            })
            continue
        targets = _target_arms(issue, request)
        missing = sorted(name for name in targets if name not in arms)
        if missing:
            problems.append({
                "issue_id": issue_id, "operation": operation, "target": ",".join(missing),
                "reason": f"意见要求修改不存在的实验臂 {','.join(missing)}；修订通道无法创建该臂",
            })
    return problems


def escalation_reason(problems: list[dict]) -> str:
    """生成可直接展示给研究者的人工复核理由。"""
    items = "；".join(f"{item['issue_id']}（{item['operation']} · {item['target']}）"
                      for item in problems)
    detail = problems[0]["reason"] if problems else ""
    return (f"结构修订超出当前机制 · {items} · {detail} · "
            "已保留原协议和审查意见，等待人工决定是否接受该设计边界或改用其他方案")
