"""将用户原文转换成带证据的约束，交给确定性 Resolver。"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlsplit

from ..contracts.loader import validate_artifact
from .budget import BudgetError
from .dataset_catalog import DATASETS, dataset_name_key
from .dataset_formats import TABLE_FORMATS

DATASET_CONSTRAINT_REPAIRS = 2

URL_PATTERN = re.compile(r"""https?://[^\s<>"'，。；！）]+""", re.I)
_PROVIDER_ID = re.compile(r"\b(uci|openml|zenodo)\s*(?:dataset\s*|record\s*)?(?:id\s*)?[:#]?\s*(\d+)\b", re.I)
_HUB_ID = re.compile(r"\b(?:hf|hugging\s*face)\s*:\s*([\w.-]+/[\w.-]+)", re.I)
_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:a-zA-Z0-9]+")
_HASH = re.compile(r"\b[a-fA-F0-9]{64}\b")
_PROVIDERS = {"uci": r"\buci\b", "openml": r"\bopenml\b", "huggingface": r"\bhugging\s*face\b|\bhf\b",
              "zenodo": r"\bzenodo\b", "sklearn": r"\b(?:sklearn|scikit-learn)\b"}
_NEGATIVE = re.compile(r"禁止|不能|不得|不允许|不要|不使用|排除|\b(?:exclude|avoid|never|do not|don't|must not|cannot|not)\b", re.I)
_PREFER = re.compile(r"优先|最好|倾向|例如|比如|\b(?:prefer|preferably|ideally|for example)\b", re.I)
_REQUIRE = re.compile(r"使用|采用|指定|仅限|\b(?:use|must|only|require[ds]?)\b", re.I)
_CONDITIONAL = re.compile(r"如果|除非|否则|或(?:者|改用)|\b(?:if|unless|otherwise|or)\b", re.I)
_INACCESSIBLE = re.compile(r"无法访问|无法下载|不可访问|\b(?:inaccessible|unreachable|cannot be accessed|cannot be downloaded)\b", re.I)
_OPEN = re.compile(r"开放(?:许可|数据)|公开|open[- ](?:licen[cs]e|data)|public|CC\s*BY", re.I)
_CITATION = re.compile(r"论文(?:中|使用|提到|报告)|文献(?:中|使用|提到)|\b(?:paper|study|authors)\s+(?:used|reports?|mentions?)\b", re.I)
_SPLIT = re.compile(r"[。；，、！？\n;,!]+|(?<!\d)\.(?:\s+|$)|\bbut\b|但是|但(?=如果|允许|不能|不要)")
_CONTEXT = re.compile(
    r"数据[集源表文件]|表格数据|训练数据|\b(?:datasets?|data source|data file|tabular data)\b|"
    r"\b(?:uci|openml|zenodo|hugging\s*face|sklearn)\b|目标列|target column|sha256|(?:https?://|local:)", re.I)
_MARKED = {
    "target": re.compile(r"(?:目标列|target\s+column)\s*(?:[:：=]|为|是|\bis\b)\s*[\"'\x60]?([\w .-]+)", re.I),
    "file": re.compile(r"(?:归档成员|文件名|\b(?:member|file(?:name)?)\b)\s*[:：=]?\s*[\"']?([\w./-]+\.(?:csv|tsv|jsonl?|arff|parquet))", re.I),
    "revision": re.compile(r"(?:版本|\b(?:version|revision)\b)\s*[:：=]?\s*([a-fA-F0-9]{40}|[vV]?\d+(?:[.\-]\d+)*)", re.I),
    "format": re.compile(r"(?:格式|\bformat\b)\s*[:：=]?\s*(csv|tsv|jsonl?|parquet|arff)\b", re.I),
}


def dataset_digest(value: object) -> str:
    """生成用于冻结请求的稳定摘要。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def task_dataset_digest(task: dict) -> str:
    """限定约束快照的输入为冻结任务中用户实际提供的字段。"""
    return dataset_digest({key: task.get(key) for key in ("question", "background", "constraints", "dataset_input")})


def text_urls(text: str) -> list[str]:
    """提取原文 URL，剥离句尾标点。"""
    return list(dict.fromkeys(url.rstrip(").,]") for url in URL_PATTERN.findall(text)))


def _identity_mentions(text: str) -> set[str]:
    """提取强身份锚点和独立出现的目录别名，保留共享别名的多个候选。"""
    ids = {f"{name.lower()}:{int(value)}" for name, value in _PROVIDER_ID.findall(text)}
    ids.update(f"hf:{value}" for value in _HUB_ID.findall(text))
    ids.update(f"doi:{value.rstrip('.').casefold()}" for value in _DOI.findall(text))
    matches = []
    for row in DATASETS:
        for alias in (row["dataset_id"], row["name"], *row["aliases"]):
            pattern = re.escape(alias).replace(r"\ ", r"[\s_-]+")
            for match in re.finditer(r"(?<![A-Za-z0-9])" + pattern + r"(?![A-Za-z0-9])", text, re.I):
                matches.append((match.start(), match.end(), row["canonical_id"]))
    for start, end, identity in matches:
        if not any(lo <= start and hi >= end and (lo, hi) != (start, end) for lo, hi, _ in matches):
            ids.add(identity)
    return ids


def _entities(clause: str) -> dict:
    """返回可以从引用片段独立复核的实体。"""
    values = {key: [match[1].strip().rstrip(".")] if (match := pattern.search(clause)) else []
              for key, pattern in _MARKED.items()}
    values["identities"] = sorted(_identity_mentions(clause))
    values["providers"] = [name for name, pattern in _PROVIDERS.items() if re.search(pattern, clause, re.I)]
    values["sha256"] = [digest.lower() for digest in _HASH.findall(clause)]
    values["source"] = text_urls(clause) + re.findall(r"\blocal:[^\s,;，。；]+", clause)
    return values


def _fallback(text: str) -> tuple[list[dict], bool]:
    """处理单一作用域内的明确要求，对条件和复合语义请求模型解析。"""
    rules = []
    complex_text = False
    for clause in (value.strip() for value in _SPLIT.split(text) if value.strip()):
        if _CITATION.search(clause) and not re.search(r"必须|只能|\bmust\b", clause, re.I):
            continue
        values = _entities(clause)
        negative = bool(_NEGATIVE.search(clause))
        preferred = bool(_PREFER.search(clause))
        required = bool(_REQUIRE.search(clause))
        if not _CONTEXT.search(clause) and not any(values.values()) and not _CONDITIONAL.search(clause):
            continue
        explicit_ids = len(_PROVIDER_ID.findall(clause)) + len(_HUB_ID.findall(clause))
        if (_CONDITIONAL.search(clause) or explicit_ids > 1 or (negative and preferred) or
                re.search(r"必须|只能|仅限|\b(?:must|only)\b", clause, re.I) and not any(values.values())):
            complex_text = True
            continue
        def add(kind, value):
            rules.append({"kind": kind, "value": value, "evidence": clause})

        ids = values.pop("identities")
        if ids:
            kind = "exclude_identity" if negative else "prefer_identity" if preferred else "require_identity"
            for identity in ids:
                add(kind, identity)
        providers = values.pop("providers")
        if not ids:
            for provider in providers:
                if negative or preferred or required and re.search(r"仅|只|only", clause, re.I):
                    add("exclude_provider" if negative else "prefer_provider" if preferred else "require_provider", provider)
        if negative or preferred:
            complex_text |= any(values.values())
            continue
        for key, items in values.items():
            for value in items:
                if key == "source" and not (
                    required or value.startswith("local:") or
                    urlsplit(value).path.rsplit(".", 1)[-1].lower() in TABLE_FORMATS | {"zip"} or
                    "/resolve/" in urlsplit(value).path
                ):
                    complex_text = True
                    continue
                add(key, value)
        if _OPEN.search(clause) and re.search(r"许可|license|licence", clause, re.I):
            add("license", "open")
    return rules, complex_text


def _check_model(rules: list[dict], origins: list[str]) -> None:
    """检查模型输出的引用范围、实体和受控语义值。"""
    validate_artifact("dataset_constraints", rules)
    fallback, _ = _fallback("\n".join(origins))
    polarities = {(row["value"], row["kind"]) for row in fallback if row["kind"].endswith("_identity")}
    for rule in rules:
        kind, value, quote = (rule[key] for key in ("kind", "value", "evidence"))
        if not any(quote in origin for origin in origins):
            raise ValueError("数据约束缺少用户原文证据")
        anchors = _entities(quote)
        if kind.endswith("_identity"):
            grounded = value in anchors["identities"]
            grounded &= not any(item == value and polarity != kind for item, polarity in polarities)
            if kind == "require_identity":
                grounded &= not bool(_NEGATIVE.search(quote) or _PREFER.search(quote) or _CONDITIONAL.search(quote))
            if kind == "exclude_identity":
                grounded &= bool(_NEGATIVE.search(quote))
            elif kind == "prefer_identity":
                grounded &= bool(_PREFER.search(quote) or _CONDITIONAL.search(quote))
        elif kind.endswith("_provider"):
            grounded = value in anchors["providers"] and (
                kind != "exclude_provider" or bool(_NEGATIVE.search(quote)))
            if kind == "prefer_provider":
                grounded &= bool(_PREFER.search(quote))
            elif kind == "require_provider":
                grounded &= not bool(_PREFER.search(quote) or _NEGATIVE.search(quote))
        elif kind in anchors:
            grounded = any(value.casefold() == entity.casefold() for entity in anchors[kind])
            if kind == "source":
                grounded &= not bool(_NEGATIVE.search(quote) or _PREFER.search(quote) or _CITATION.search(quote))
        elif kind == "alternative":
            grounded = bool(re.search(r"其他|替代|允许|备选|\b(?:alternativ\w*|fallback|other)\b", quote, re.I))
            grounded &= value in {"inaccessible", "unsuitable"}
            grounded &= value == ("inaccessible" if _INACCESSIBLE.search(quote) else "unsuitable")
        elif kind.endswith("license"):
            grounded = value == "open" and bool(_OPEN.search(quote)) or value.casefold() in quote.casefold()
        elif kind in {"offline", "no_paid_apis"}:
            pattern = r"离线|不联网|\boffline\b" if kind == "offline" else r"不.*付费|禁.*付费|\bno paid\b"
            grounded = value == "true" and bool(re.search(pattern, quote, re.I))
        elif kind == "ambiguity":
            grounded = bool(_CONTEXT.search(quote) and (_CONDITIONAL.search(quote) or
                            _NEGATIVE.search(quote) or _identity_mentions(quote)))
        else:
            grounded = value.casefold() in quote.casefold()
        if not grounded:
            raise ValueError(f"数据约束引用无法核实 {kind}={value}")


def _validate_model_constraints(model: list[dict], origins: list[str], text: str,
                                fallback_rules: list[dict], complex_text: bool) -> None:
    """校验模型规则，并把可定位的校验错误返回给调用方做模型修复。"""
    _check_model(model, origins)
    model_entities = {(row["kind"], row["value"]) for row in model}
    reported_ids = {row["value"] for row in [*fallback_rules, *model] if row["kind"].endswith("_identity")}
    if (complex_text and not {f"{provider.lower()}:{int(number)}" for provider, number in
                            _PROVIDER_ID.findall(text)} <= reported_ids
            and not any(row["kind"] == "ambiguity" for row in model)):
        raise ValueError("模型漏掉复杂数据约束中的明确 ID")
    if any(row["kind"] == "exclude_identity" and ("exclude_identity", row["value"]) not in model_entities
           for row in fallback_rules):
        raise ValueError("模型漏掉明确排除的身份")
    if complex_text and not model:
        raise ValueError("模型未解释数据约束中的复杂作用域")


def parse_dataset_constraints(task: dict, chat=None) -> dict:
    """由 PLAN 调用共享模型，把用户原文约束及证据写成冻结快照。"""
    origins = [str(task.get(key) or "") for key in ("question", "background")]
    text = "\n".join(origins)
    rules, complex_text = _fallback(text) if _CONTEXT.search(text) or _identity_mentions(text) else ([], False)
    mode = "DETERMINISTIC"
    parser_error = None
    parser_attempts = 0
    if chat is not None and _CONTEXT.search(text):
        base_prompt = (
            "从用户的原始任务提取数据约束。返回 JSON 对象 {rules: [...]}. 每项含 kind,value,evidence。"
            "evidence 必须是 question 或 background 的连续原文，覆盖否定词、偏好和条件。"
            "只提取用户明确表达的要求，不推断数据是否存在或许可有效，不输出不存在于原文的标识。"
            "kind 可用 require_identity/exclude_identity/prefer_identity，使用规范 ID 如 uci:17。"
            "也可用 require_provider/prefer_provider/exclude_provider（uci,openml,huggingface,zenodo,sklearn），"
            "source（明确数据链接或本地引用）、revision、file、sha256、target、format、license、domain、modality、"
            "alternative（inaccessible 或 unsuitable）、alternative_domain、alternative_modality、alternative_license、"
            "query、offline、no_paid_apis、ambiguity。query、领域和模态使用原文片段。开放许可用 open。"
            "优先/条件尝试用 prefer_identity。存在无法确定作用域的要求请用 ambiguity。"
            "区分数据源与数据使用。排除某些特征、样本清洗和折内处理属于数据审计与实验设计，"
            "单凭这些要求不得登记为数据源歧义或排除整个数据集。"
            "文献、背景链接或示例不构成数据约束。没有约束时返回空列表。"
        )
        messages = [
            {"role": "system", "content": base_prompt},
            {"role": "user", "content": json.dumps(dict(zip(("question", "background"), origins)), ensure_ascii=False)},
        ]
        for attempt in range(DATASET_CONSTRAINT_REPAIRS + 1):
            parser_attempts += 1
            reply = None
            try:
                reply = chat(messages)
                model = reply["rules"]
                _validate_model_constraints(model, origins, text, rules, complex_text)
            except (BudgetError, KeyError, TypeError, ValueError) as exc:
                parser_error = f"{type(exc).__name__}: {exc}"[:500]
                if isinstance(exc, BudgetError) or attempt >= DATASET_CONSTRAINT_REPAIRS:
                    break
                if reply is not None:
                    messages.append({"role": "assistant",
                                     "content": json.dumps(reply, ensure_ascii=False, default=str)})
                messages.append({"role": "user", "content": json.dumps({
                    "validation_error": parser_error,
                    "instruction": (
                        "请修正上述数据约束校验错误：保留原文中明确的 ID、排除项和复杂作用域，"
                        "所有 evidence 必须是 question 或 background 的连续原文。"
                        "只返回完整 JSON 对象 {rules: [...]}。"
                    ),
                }, ensure_ascii=False)})
                continue
            else:
                # 条件范围内的偏好由模型表达，独立的明确锚点仍然保留。
                rules = [*rules, *model]
                mode = "LLM_GROUNDED"
                parser_error = None
                break
        else:
            mode = "DETERMINISTIC_FALLBACK"
        if mode != "LLM_GROUNDED":
            mode = "DETERMINISTIC_FALLBACK"
    if complex_text and mode != "LLM_GROUNDED":
        quote = next((part for part in origins if _CONTEXT.search(part)), text)
        rules.append({"kind": "ambiguity", "value": "无法可靠确定数据约束的作用域", "evidence": quote[:1500]})
        if parser_error is None:
            parser_error = (
                "未提供模型约束解析器，复杂数据约束作用域只能保守标记"
                if chat is None else "模型解析未消除复杂数据约束的作用域歧义"
            )
    constraints = task.get("constraints", {})
    for row in constraints.get("dataset", []):
        kind, value = row["kind"], row["value"]
        rules.append({"kind": kind, "value": value, "evidence": f"constraints.dataset/{kind}={value}"})
    if task.get("dataset_input"):
        rules.append({"kind": "source", "value": "input:dataset", "evidence": "task.dataset_input"})
    rules = [dict(items) for items in dict.fromkeys(tuple(rule.items()) for rule in rules)]
    validate_artifact("dataset_constraints", rules)
    return {"version": 1, "task_sha256": task_dataset_digest(task), "rules": rules, "parser": mode,
            "parser_attempts": parser_attempts,
            "offline": bool(constraints.get("offline") or any(
                row["kind"] == "offline" and row["value"] == "true" for row in rules)),
            "no_paid_apis": constraints.get("no_paid_apis") is not False or any(
                row["kind"] == "no_paid_apis" and row["value"] == "true" for row in rules),
            **({"parser_error": parser_error} if parser_error else {})}
