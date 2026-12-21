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
    kind = record.get("kind")
    if kind not in {"evaluation", "experiment", "scientific"}:
        raise ContractError("待复核草案与原审核记录不一致")
    if kind == "scientific":
        expected = record.get("record_sha256")
        if not expected or digest({key: value for key, value in record.items()
                                   if key != "record_sha256"}) != expected:
            raise ContractError("待复核科学协议记录摘要不匹配")
    if (draft.get("hypothesis_id") not in (None, hypothesis["hypothesis_id"])
            or digest(draft) != record.get("draft_sha256")):
        raise ContractError("待复核草案与原审核记录不一致")
    return record


def _bind_pending_scientific_reviews(root: Path, tree: dict) -> bool:
    """旧检查点未保存科学协议路径时，从候选协议目录补齐可复核绑定。"""
    pending = set(tree["pending_protocol_review"].get("hypothesis_ids") or [])
    changed = False
    for hypothesis in tree.get("hypotheses", []):
        identifier = hypothesis.get("hypothesis_id")
        if identifier not in pending:
            continue
        review = hypothesis.setdefault("protocol_review", {})
        if review.get("path"):
            continue
        directory = (hypothesis_directory(root, identifier) / "protocols").resolve()
        scientific = sorted(directory.glob("scientific-v*.json"))
        experiments = sorted(directory.glob("experiment-v*.json"))
        if not scientific or experiments:
            continue
        path = scientific[-1]
        record = read_json(path)
        if record.get("kind") != "scientific":
            continue
        if digest(record.get("draft") or {}) != record.get("draft_sha256"):
            continue
        review.update(
            path=record.get("path") or path.relative_to(root).as_posix(),
            kind="scientific",
            version=record.get("version"),
            last_review_version=record.get("version"),
            issues=list(record.get("issues") or []),
            reason=review.get("reason") or record.get("reason") or "科学协议待人工复核",
            verdict=review.get("verdict") or "HUMAN_REVIEW_REQUIRED",
            needs_manual_resolution=True,
        )
        changed = True
    return changed


def _review_findings(review: dict, record: dict) -> list[dict]:
    """整理人工复核问题，并把执行器无法映射的科学设计显式交给研究者。"""
    findings = list(review.get("issues") or record.get("issues") or [])
    capability = record.get("execution_assessment") or {}
    if (record.get("kind") == "scientific" and isinstance(capability, dict)
            and capability.get("status") == "UNSUPPORTED"):
        known = {identify_issue(finding)["issue_id"] for finding in findings}
        if "execution_mapping" not in known:
            findings.append({
                "issue_id": "execution_mapping", "category": "execution_capability",
                "field": "design.groups",
                "reason": capability.get("reason") or "当前执行器无法逐项映射本次科学设计。",
                "action": "说明如何调整组别、测量或来源以适配当前执行器，或明确保留哪些对照组和指标。",
                "human_input": {
                    "question": "请给出执行映射的人工修订意见",
                    "description": "当前执行器只能逐项映射 baseline/candidate（generated 执行器可额外一个 control），"
                                   "且每个测量、来源和主张需要唯一对应；请说明希望如何简化设计或调整比较结构。",
                    "required": True,
                },
            })
    if not findings:
        findings = [{
            "field": "protocol", "reason": review["reason"], "action": "说明希望怎样修订本候选协议",
        }]
    return findings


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
        findings = _review_findings(review, record)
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
    if _bind_pending_scientific_reviews(root, tree):
        save_review_form(root, tree)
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
        elif rows[identifier].get("kind") == "scientific" or review.get("kind") == "scientific":
            _submit_scientific_review(root, hypothesis, review, rows[identifier], answer, form)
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


def _submit_scientific_review(root: Path, hypothesis: dict, review: dict, row: dict,
                              answer: dict, form: dict) -> None:
    """把科学协议表单写入版本绑定的反馈，供 Planner 下一版确定性读取。"""
    from .scientific_protocol import submit_scientific_feedback

    identifier = hypothesis["hypothesis_id"]
    record = review_record(root, hypothesis)
    if (not record or row.get("review_path") != review.get("path")
            or record.get("kind") != "scientific"
            or row.get("draft_sha256") != record.get("draft_sha256")):
        raise ContractError("人工表单缺少可核验的科学协议草案，或所绑定的版本已变化")
    questions = {item["issue_id"]: item for item in row.get("questions", [])}
    answers = answer.get("fields", {})
    if set(answers) != set(questions):
        raise ContractError("请填写该候选的全部科学协议复核字段")
    structured = {}
    lines = []
    for issue_id, entry in answers.items():
        question = questions[issue_id]
        value = entry["value"]
        structured[issue_id] = {
            "field": question["field"], "question": question["question"],
            "value": value, "source": entry.get("source"),
        }
        lines.append(f"- {question['field']}（{issue_id}）：{value}")
    payload = {
        "hypothesis_id": identifier,
        "record_sha256": record.get("record_sha256"),
        "record_version": record.get("version"),
        "form_id": form["form_id"],
        "feedback": "研究者人工复核意见：\n" + "\n".join(lines),
        "answers": structured,
    }
    submit_scientific_feedback(root, payload)
    hypothesis["status"] = review.get("return_status") or "QUEUED"
    review["resume_requested"] = True
    for key in ("human_review", "human_revision", "failure_category",
                "human_priority_recorded", "human_submission"):
        review.pop(key, None)
    review["human_feedback"] = {
        "form_id": form["form_id"], "version": record.get("version"),
        "record_sha256": record.get("record_sha256"), "answers": structured,
    }
    hypothesis.pop("failure_reason", None)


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
