"""协议复核表单、人工答复及检查点保存。"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path

from ..contracts.loader import ContractError, now_iso, read_json, validate_artifact, write_json_atomic
from .layout import hypothesis_directory
from .protocol_management import digest, field_value, identify_issue


@contextmanager
def review_form_session(root: Path, *, lock_path: Path | None = None):
    """互斥保存表单和推进研究树，进程退出时由系统释放文件锁。"""
    path = lock_path or root / "research" / "human_review.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ContractError("另一个终端或进程正在处理此研究的检查点") from exc
        yield


def review_record(root: Path, hypothesis: dict) -> dict:
    """从原位置加载待复核草案，并核对候选及草案摘要。"""
    review = hypothesis.get("protocol_review") or {}
    relative = review.get("path")
    if not relative:
        return {}
    path = (root / relative).resolve()
    if path.parent != (hypothesis_directory(root, hypothesis["hypothesis_id"]) / "protocols").resolve():
        raise ContractError("待复核协议路径与候选不一致")
    if not path.is_file():
        raise ContractError("待复核的版本记录缺失，请检查原运行目录")
    record = read_json(path)
    draft = record.get("draft", {})
    if (record.get("kind") not in {"evaluation", "experiment"}
            or draft.get("hypothesis_id") not in (None, hypothesis["hypothesis_id"])
            or digest(draft) != record.get("draft_sha256")):
        raise ContractError("待复核草案与原审核记录不一致")
    return record


def build_review_form(root: Path, tree: dict) -> dict:
    """按待复核候选和问题生成表单，兼容未登记人工输入字段的历史检查点。"""
    pending = tree["pending_protocol_review"]
    candidates = []
    answers = {}
    for hypothesis in tree["hypotheses"]:
        identifier = hypothesis["hypothesis_id"]
        if identifier not in pending["hypothesis_ids"]:
            continue
        review = hypothesis["protocol_review"]
        record = review_record(root, hypothesis)
        draft = record.get("draft", {})
        findings = review.get("issues") or record.get("issues") or [{
            "field": "protocol", "reason": review["reason"], "action": "说明希望怎样修订本候选协议",
        }]
        questions = []
        clarifications = review.get("clarifications", {})
        prior_answers = review.get("human_submission", {}).get("answers", {})
        if clarifications:
            answers[identifier] = {"decision": "continue", "fields": {
                key: value for key, value in prior_answers.items() if key not in clarifications
            }}
        for finding in findings:
            item = identify_issue(finding)
            human = item.get("human_input") or {}
            recommendation = human.get("recommended_value") or item.get("revision_example")
            field = item["field"].removeprefix("draft.")
            technical = field.startswith("experimental_procedure")
            if technical and not recommendation and item["issue_id"].startswith("legacy-"):
                recommendation = f"请 Planner 针对「{item['reason']}」{item['action']}，并由步骤校验器重新验证。"
            required = (human.get("required", not technical) or not recommendation or
                        field.split(".", 1)[0] in {"primary_metric", "primary_endpoint", "primary_claim",
                                                    "research_question", "amendment", "constraints", "budget"})
            if clarification := clarifications.get(item["issue_id"]):
                prior = prior_answers[item["issue_id"]]["value"]
                item = {**item, "reason": f"{clarification}（原答复：{prior}）"}
                human = {"question": "请补充上述缺少的决定"}
                required, recommendation = True, None
            questions.append({
                "issue_id": item["issue_id"], "field": item["field"],
                "reason": item["reason"], "question": human.get("question") or item["action"],
                "description": human.get("description") or item.get("criterion") or (
                    "决定该组的训练和推理步骤，以及各步骤可以使用的输入和输出。" if technical else item["reason"]),
                "required": required,
                "recommended_value": recommendation,
                "current_value": field_value(draft, item["field"].removeprefix("draft.")),
            })
        candidates.append({"hypothesis_id": identifier, "claim": hypothesis["claim"],
                           "kind": record.get("kind", review.get("kind", "experiment")),
                           "review_path": review.get("path"), "draft_sha256": record.get("draft_sha256"),
                           "reason": review["reason"], "questions": questions})
    return {"form_id": digest({"research_id": tree["research_id"], "candidates": candidates}),
            "candidates": candidates, "answers": answers}


def load_review_form(root: Path) -> tuple[dict, dict]:
    """读取或建档表单；恢复时复用已有输入并防止关联到另一份审核。"""
    path = root / "research/tree.json"
    tree = read_json(path)
    if tree.get("status") != "WAITING_HUMAN" or not tree.get("pending_protocol_review"):
        raise ContractError("当前没有待人工复核的协议")
    expected = build_review_form(root, tree)
    form = tree["pending_protocol_review"].get("form")
    if form is None:
        form = expected
        tree["pending_protocol_review"]["form"] = form
        save_review_form(root, tree)
    elif (form["form_id"] != expected["form_id"] or form["candidates"] != expected["candidates"]):
        raise ContractError("待复核内容已变化，请核对原检查点")
    return tree, form


def save_review_form(root: Path, tree: dict) -> None:
    """在每次确认字段后保存输入，支持中途中断与续填。"""
    tree["updated_at"] = now_iso()
    validate_artifact("research_tree", tree)
    write_json_atomic(root / "research/tree.json", tree)


def validate_review_answers(form: dict) -> None:
    """提交时校验每个候选的明确选择、必填值与推荐值来源。"""
    answers = form["answers"]
    if set(answers) != {row["hypothesis_id"] for row in form["candidates"]}:
        raise ContractError("请完成所有待复核候选的选择")
    for row in form["candidates"]:
        answer = answers[row["hypothesis_id"]]
        if answer.get("decision") == "stop":
            continue
        if answer.get("decision") != "continue":
            raise ContractError("候选须明确选择继续或终止")
        questions = {q["issue_id"]: q for q in row["questions"]}
        values = answer.get("fields", {})
        if set(values) != set(questions):
            raise ContractError("请填写该候选的全部复核字段")
        for identifier, value in values.items():
            question = questions[identifier]
            if not isinstance(value.get("value"), str) or not value["value"].strip():
                raise ContractError(f"人工复核答案为空 · {question['field']}")
            source = value.get("source")
            if source == "recommended":
                if question["required"] or value["value"] != question["recommended_value"]:
                    raise ContractError(f"该字段必须由研究者填写 · {question['field']}")
            elif source != "user":
                raise ContractError("人工复核答案缺少有效来源")


def submit_review_form(root: Path) -> dict:
    """提交完整表单；终止单个候选或将人工意见交回对应阶段重新审核。"""
    tree, form = load_review_form(root)
    validate_review_answers(form)
    rows = {row["hypothesis_id"]: row for row in form["candidates"]}
    previous_attempts = {}
    for hypothesis in tree["hypotheses"]:
        identifier = hypothesis["hypothesis_id"]
        if identifier not in rows:
            continue
        answer = form["answers"][identifier]
        review = hypothesis["protocol_review"]
        previous_attempts[identifier] = tree.get("protocol_revision_state", {}).pop(identifier, {})
        if answer["decision"] == "stop":
            hypothesis.update(status="USER_TERMINATED", failure_reason="研究者终止本候选的协议及后续研究")
        else:
            hypothesis["status"] = review["return_status"]
            review["resume_requested"] = True
            review.pop("human_review", None)
            review.pop("human_revision", None)
            review.pop("failure_category", None)
            review.pop("human_priority_recorded", None)
            hypothesis.pop("failure_reason", None)
            source = review_record(root, hypothesis)
            prior = source.get("context", {}).get("human_review", {}).get("submission", {})
            plan = prior.get("confirmation_plan")
            review["human_submission"] = {
                "form_id": form["form_id"], "candidate": rows[identifier], "answers": answer["fields"],
                **({"confirmation_plan": plan} if plan and plan == source["draft"].get("confirmation_plan") else {}),
            }
    tree["events"].append({"at": now_iso(), "event": "USER_PROTOCOL_REVIEW_SUBMITTED",
                           "id": tree["research_id"], "form": form, "previous_attempts": previous_attempts})
    tree.pop("pending_protocol_review")
    tree.update(status="RESEARCHING", termination_reason=None, current_hypothesis_id=None)
    save_review_form(root, tree)
    return tree


def record_confirmation_plan(root: Path, identifier: str, plan: dict, clarification: str) -> None:
    """在确认运行前保存研究者补充的定量计划，保留表单原文和 Pilot。"""
    tree = read_json(root / "research/tree.json")
    if tree["status"] not in {"WAITING_HUMAN", "COMPONENT_PAUSED"} or not clarification.strip():
        raise ContractError("只能在研究检查点记录明确的确认方案补充")
    candidate = next((h for h in tree["hypotheses"] if h["hypothesis_id"] == identifier), None)
    review = (candidate or {}).get("protocol_review") or {}
    submission = review.get("human_submission")
    if not submission or candidate["status"] != "PROMISING":
        raise ContractError("该候选没有已提交的确认实验复核")
    runs = [n for n in tree["nodes"] if n.get("hypothesis_id") == identifier and n.get("spec")]
    if (not runs or runs[-1]["status"] != "VERIFIED"
            or any(n["spec"]["experiment_kind"] != "PILOT" for n in runs)):
        raise ContractError("候选须有已核验的 Pilot，且尚未启动确认实验")
    validate_artifact("experiment", {**runs[-1]["spec"], "confirmation_plan": plan}, source="人工确认计划")
    submission["confirmation_plan"] = plan
    submission["clarification"] = clarification
    review.pop("human_review", None)
    review.pop("human_revision", None)
    review.pop("human_priority_recorded", None)
    tree["events"].append({"at": now_iso(), "event": "USER_CONFIRMATION_PLAN_RECORDED", "id": identifier,
                           "plan": plan, "clarification": clarification})
    save_review_form(root, tree)
