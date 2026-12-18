"""发现并冻结可执行实验的数据、权重和其他输入。"""
from __future__ import annotations

import csv
from http.client import HTTPException
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from zipfile import BadZipFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..contracts.loader import load_task, now_iso, read_json, sha256_file, validate_artifact, write_json_atomic
from .backends import GENERATED, ExecutionBackend
from .catalog import DATASET_LOADERS, load_dataset_bundle
from .dataset_constraints import dataset_digest, task_dataset_digest
from .dataset_formats import extract_zip, inspect_dataset, records
from .dataset_providers import license_status
from .dataset_sources import DISCOVER, dataset_size, open_public_dataset, validate_public_dataset_url

# task.budget 中资源预算的默认值；任务快照未显式填写时使用，避免把 Worker 限制回固定白名单。
RESOURCE_BUDGET_DEFAULTS = {
    "max_cpu_cores": 4,
    "max_memory_gb": 8,
    "max_disk_gb": 20,
    "max_gpu_count": 0,
}

GENERATED_CAPABILITY = {
    "executor_id": GENERATED,
    "backend_id": ExecutionBackend.GENERATED_PYTHON.value,
    "scope": "按研究协议生成完整的 Python 实验代码，准备外部数据、可选预训练权重及声明的 Python 依赖；"
             "实验组数、方法和指标由协议决定，不要求预先登记算法。",
    "capabilities": [
        "获取或处理已经授权的数据，完成清洗、拆分、增强和采样。",
        "编写模型、算法、训练流程和自定义函数。",
        "使用协议声明的第三方 Python 依赖。",
        "执行任意数量的实验组及复杂的模型比较。",
        "产生指标计算所需的自定义原始观测，并可保存中间产物、训练日志和模型结果。",
        "按指标定义的数据采集要求保存额外观测产物，供指标 Builder 构建计算实现。",
    ],
    "resource_contract": """generated_plan 必填 task_type(classification/regression/structured/clustering)、dataset、metrics，可选 assets、packages、compute_requirements。
dataset 包含 ref、source、format(csv/tsv/json/jsonl/arff/parquet)。监督任务必须指定 target；聚类只有外部参考标签时才指定 target。CSV 可选 delimiter。可用 features 显式指定输入列，max_rows 固定抽样上限。
dataset.source 可用支持平台的公开直达 HTTPS 文件、builtin:<登记数据集 ID> 或 input:dataset。
只知道公开数据集名称时写 discover:public，把所需名称放在 ref，并提供可核对的格式和字段需求。
内置数据由加载器生成 CSV，使用 format=csv、target=target，按已登记的真实字段写入输入列，可省略 features。
input:dataset 仅在 task_dataset_input 存在时使用，沿用其 format，目标列由用户背景或已知数据结构确定。
本地 legacy 引用 local:相对路径须来自用户背景的明确声明。公开镜像须对应同一版本。不将目标别名或泄漏标签的列列为 features。
assets 每项含 name、source，可选 revision、sha256、license；使用明确文件链接提供权重、tokenizer 等。packages 为 Worker 实际 import 的模块名，例如发行包 scikit-learn 的导入名是 sklearn。需要新安装依赖或固定版本时在 environment.requirements 写 PEP 508 约束（如 ctgan>=0.10、torch>=2.0）；系统优先复用已有环境，必要时才在统一目录创建独立虚拟环境并冻结版本。
compute_requirements 用 cpu_cores、memory_gb、disk_gb、gpu(none/optional/required) 和 wall_seconds 声明预计资源需求；程序按任务资源预算核定是否值得尝试。
metrics 为指标名到定义的映射，含 recipe、direction，可附 description。内置分类 accuracy、macro_f1、balanced_accuracy；class_precision 和 class_recall 需要指定编码正类 positive_label。回归 mae/rmse；结构化 exact_match；聚类 ari/nmi/silhouette。
内置指标由系统样例核验；不要为内置指标提供 checks。selection_stability_jaccard 要求各组按同一训练子采样方案报告特征集合，由评分器计算两两 Jaccard。
data_interventions 声明由控制器执行的公共数据处理。相同配置与种子使用相同的配对随机过程。missingness 使用 MCAR、MAR 或 MNAR，可应用于训练折和评价特征；MAR 须选择保持观测的数值 driver_column。label_noise 使用 symmetric 且限训练折。class_downsampling 使用 stratified，指定 class_id，rate 表示移除比例。已经在控制器执行的干预，实验步骤只记录其影响。
概率评价 brier_score 为所有类别概率的平方误差之和再按样本取均值（0–2），ece 为等宽 top-label ECE（bins 默认为10），均 minimize，需要完整概率向量。伪标签评价 pseudo_label_coverage 和 pseudo_label_accuracy 均 maximize。使用训练审计必须在 generated_plan 声明 audit_labeled_fraction（0到1之间，代表保留真标签的训练比例）；控制器留存其余训练池真值，覆盖率分母是无标签池总数，没有选中伪标签时准确率无定义。含纯监督对照时，伪标签准确率通过分臂辅助审计报告，选各组都可计算的指标作配对主次指标。
新论文公式须给 paper_id、source_quote（证据中 metrics 引句原文）、description、至少两个预期答案不同的 checks。分类 confusion_formula 用 tp/fp/fn/tn、正类编码 positive_label、有限算术和 max 等书写。数值分类/回归 mean_formula 用 pred 和 target、比较及算术，逐样本算出后取均值。概率公式 probability_formula 逐样本可用 p_true（真实类概率）、confidence、correct、squared_error（多类概率平方误差和），取均值。训练池 audit_formula 可用 pool_size、selected、correct 三个计数，需 audit_labeled_fraction。程序检查样例，独立审稿核对论文口径，然后在项目级登记。后续可按所提供的 registered 引用复用，新实验会将完整定义冻结。没有可核对出处时应标记缺证据。聚类 ari/nmi/silhouette 的方向均为 maximize。
clustering 可设置 feature_scaling（none 或 standardize_train，默认 none）与 distance（euclidean 或 manhattan，默认 euclidean）。
实验需说明簇数选择、距离、预处理、预先固定的种子和未见样本如何分簇。
dataset_candidates 包含 dataset.ref，metric_candidates 包含指标名。baseline_candidates 和 method_candidates 提供明确且不同的方法方案。
未登记的算法或观测不需要预先加入平台目录；Worker 会按协议尝试实现，只有在实际运行失败或超过资源预算时才报告具体原因。""",
}


def resource_budget_limits(budget: dict | None) -> dict:
    """返回任务实际生效的 CPU、内存、磁盘和 GPU 上限。"""
    budget = dict(budget or {})
    return {name: budget.get(name, default) for name, default in RESOURCE_BUDGET_DEFAULTS.items()}


def runtime_capacity() -> dict:
    """探测当前宿主可提供的计算容量，供资源评估和 Worker 环境准备使用。"""
    memory_gb = 0.0
    try:
        if os.name == "nt":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("memory_load", ctypes.c_ulong),
                            ("total_phys", ctypes.c_ulonglong), ("avail_phys", ctypes.c_ulonglong),
                            ("total_page", ctypes.c_ulonglong), ("avail_page", ctypes.c_ulonglong),
                            ("total_virtual", ctypes.c_ulonglong), ("avail_virtual", ctypes.c_ulonglong),
                            ("avail_extended", ctypes.c_ulonglong)]

            status = MemoryStatus()
            status.length = ctypes.sizeof(MemoryStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                memory_gb = status.total_phys / 1024 ** 3
        else:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    memory_gb = int(line.split()[1]) / 1024 ** 2
                    break
    except (OSError, ValueError, ImportError):
        memory_gb = 0.0
    try:
        disk_free_gb = shutil.disk_usage(Path(__file__).resolve().parents[3]).free / 1024 ** 3
    except OSError:
        disk_free_gb = 0.0
    gpu_count = 0
    if nvidia := shutil.which("nvidia-smi"):
        try:
            result = subprocess.run([nvidia, "-L"], capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                gpu_count = sum(line.startswith("GPU ") for line in result.stdout.splitlines())
        except (OSError, subprocess.SubprocessError):
            gpu_count = 0
    return {"cpu_cores": float(os.cpu_count() or 1), "memory_gb": round(memory_gb, 2),
            "disk_free_gb": round(disk_free_gb, 2), "gpu_count": gpu_count}


def resource_budget_problems(requirements: dict | None, budget: dict | None) -> list[str]:
    """只把明确的资源预算超限判为阻断，审查者的复杂度意见不参与此计算。"""
    if not isinstance(requirements, dict) or not requirements:
        return []
    limits = resource_budget_limits(budget)
    mapping = (("cpu_cores", "max_cpu_cores", "CPU"), ("memory_gb", "max_memory_gb", "内存"),
               ("disk_gb", "max_disk_gb", "磁盘"))
    problems = []
    for key, limit_key, label in mapping:
        value = requirements.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > limits[limit_key]:
            problems.append(f"{label}需求 {value:g} 超过预算 {limits[limit_key]:g}")
    gpu = requirements.get("gpu")
    if gpu == "required" and int(limits["max_gpu_count"]) < 1:
        problems.append(f"需要 GPU，但当前预算允许 {int(limits['max_gpu_count'])} 张")
    wall_seconds = requirements.get("wall_seconds")
    wall_minutes = (budget or {}).get("max_wall_minutes")
    if (isinstance(wall_seconds, (int, float)) and not isinstance(wall_seconds, bool)
            and isinstance(wall_minutes, (int, float)) and wall_seconds > wall_minutes * 60):
        problems.append(f"预计训练时间 {wall_seconds:g} 秒超过预算 {wall_minutes:g} 分钟")
    return problems


def runtime_capacity_problems(requirements: dict | None, capacity: dict | None = None) -> list[str]:
    """核对当前宿主实际可提供的 CPU、内存、磁盘和 GPU，防止规划超出运行条件。"""
    if not isinstance(requirements, dict) or not requirements:
        return []
    available = capacity or runtime_capacity()
    problems = []
    for key, cap_key, label in (("cpu_cores", "cpu_cores", "CPU"), ("memory_gb", "memory_gb", "内存"),
                                ("disk_gb", "disk_free_gb", "磁盘")):
        value = requirements.get(key)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value > available.get(cap_key, 0)):
            problems.append(f"{label}需求 {value:g} 超过运行环境可用 {available.get(cap_key, 0):g}")
    if requirements.get("gpu") == "required" and int(available.get("gpu_count", 0)) < 1:
        problems.append("实验需要 GPU，但当前运行环境未检测到可用 GPU")
    return problems


def validate_dataset_source(dataset: dict, input_format: str | None, *, pending: bool = False) -> None:
    """在计划与执行入口检查内置 ID 及任务数据的格式和来源。"""
    source = dataset["source"]
    if input_format:
        if source != "input:dataset" or dataset["format"] != input_format:
            raise ValueError(f"本次指定了本地数据，使用 input:dataset 和 format={input_format}")
        if dataset.get("fallback_sources"):
            raise ValueError("任务本地数据使用本次文件快照")
    elif source == "input:dataset":
        raise ValueError("input:dataset 需要用户通过 --data 提供本地数据")
    elif source == DISCOVER:
        if not pending:
            raise ValueError("公开数据集候选尚未解析")
    elif source.startswith("builtin:"):
        ref = source.removeprefix("builtin:")
        if (ref != dataset["ref"] or ref not in DATASET_LOADERS or dataset["format"] != "csv"
                or dataset.get("target") != "target" or dataset.get("delimiter", ",") != ","):
            raise ValueError("内置数据需要使用登记 ID 对应的 builtin: 来源、CSV 格式和 target 列")
    elif not pending:
        for url in (source, *dataset.get("fallback_sources", [])):
            if url.startswith("https://"):
                validate_public_dataset_url(url, allowed_host=dataset.get("source_metadata", {}).get("allowed_host"))


def validate_local_sources(config: dict, background: str) -> None:
    """候选假设中的旧式本地引用只能来自用户明确提供的文件。"""
    for resource in (config["dataset"], *config.get("assets", [])):
        for source in (resource["source"], *resource.get("fallback_sources", [])):
            if source.startswith("local:") and not re.search(
                r"""(?<![\w:])""" + re.escape(source) + r"""(?=$|[\s，。；、）`"'])""", background
            ):
                raise ValueError(f"本地资源 {source} 未由用户提供，请使用登记的 builtin: ID 或公开直链")


def generated_entry(hypothesis: dict) -> dict:
    """把本次假设动态解析成可调度的实验能力描述。"""
    config = hypothesis["generated_plan"]
    dataset = config["dataset"]
    if not hypothesis["baseline_candidates"]:
        raise ValueError("通用实验缺少对照方法")
    baseline = hypothesis["baseline_candidates"][0]
    methods = [name for name in hypothesis["method_candidates"] if name != baseline]
    if dataset["ref"] not in hypothesis["dataset_candidates"]:
        raise ValueError(f"数据契约 ref={dataset['ref']} 必须与 dataset_candidates 中一项完全一致")
    if not methods:
        raise ValueError("method_candidates 必须包含至少一个与 baseline_candidates[0] 不同的方法")
    return {
        "executor_id": GENERATED, "backend_id": ExecutionBackend.GENERATED_PYTHON.value,
        "dataset_ref": dataset["ref"], "dataset_name": dataset["ref"],
        "task_type": config["task_type"], "split_ref": "generated-holdout-v1", "baseline_ref": baseline,
        "method_refs": methods, "evaluator_ref": "generated.metrics.v1", "metrics": list(config["metrics"]),
        "metric_directions": {name: value["direction"] for name, value in config["metrics"].items()},
        "minimum_wall_seconds": 5,
    }


def _public_url(url: str) -> None:
    """检查公开、匿名的 HTTPS 地址。"""
    address = urlsplit(url)
    if (address.scheme != "https" or not address.hostname or address.username
            or address.password or address.port not in {443, None}):
        raise ValueError("实验资源需要匿名公开 HTTPS 链接")
    infos = socket.getaddrinfo(address.hostname, 443, type=socket.SOCK_STREAM)
    if any(not ipaddress.ip_address(item[4][0]).is_global for item in infos):
        raise ValueError("实验资源地址未解析到公网")


class _PublicRedirect(HTTPRedirectHandler):
    """跳转资源同样使用公开 HTTPS。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """检查跳转地址后继续下载。"""
        _public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(source: str, target: Path, root: Path | None, limit: int, deadline: float,
           *, public_dataset: bool = False, archive: bool = False, allowed_host=None) -> int:
    """按时间与字节上限保存公开下载或已授权的本地文件。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("资源准备超过实验时限")
    if source.startswith("local:"):
        if root is None:
            raise ValueError("本地资源需要配置 SCIENTIST_RESOURCE_ROOT")
        original = (root / source.removeprefix("local:")).resolve()
        if not original.is_relative_to(root) or not original.is_file():
            raise ValueError("本地资源不存在或位于授权目录之外")
        incoming = original.open("rb")
    elif public_dataset:
        options = {"allowed_host": allowed_host} if allowed_host else {}
        incoming = open_public_dataset(source, deadline, **options)
    else:
        _public_url(source)
        incoming = build_opener(_PublicRedirect()).open(
            Request(source, headers={"User-Agent": "AI-Scientist/1.0"}), timeout=min(remaining, 20))
    count = 0
    with incoming as response, target.open("xb") as handle:
        if public_dataset and response.status != 200:
            raise ValueError("数据源未返回完整文件")
        length = dataset_size(response.headers, limit, archive=archive) if public_dataset else None
        read = response.read1 if public_dataset else response.read
        while batch := read(min(1024 * 1024, max(1, limit - count + 1))):
            count += len(batch)
            if count > limit:
                raise ValueError("实验资源超过文件容量额度")
            if time.monotonic() >= deadline:
                raise TimeoutError("资源准备超过实验时限")
            handle.write(batch)
        if public_dataset and count == 0:
            raise ValueError("公开数据集为空")
        if length is not None and count != length:
            raise ValueError("公开数据集未完整下载")
    return count


def prepare_resources(directory: Path, spec: dict, *, deadline: float, byte_limit: int,
                      offline: bool, pilot: Path | None, input_run: Path | None = None,
                      frozen_from: Path | None = None) -> dict:
    """原子发布已通过检查的资源目录，失败清理中途准备的文件。"""
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / "resources"
    if destination.exists():
        raise ValueError("资源目录已经存在，请复用已冻结资源或创建新的实验运行")
    with TemporaryDirectory(dir=directory, prefix=".resources-") as staging:
        working = Path(staging)
        manifest = _prepare_resource_snapshot(working, spec, deadline=deadline, byte_limit=byte_limit,
                                              offline=offline, pilot=pilot, input_run=input_run,
                                              frozen_from=frozen_from)
        os.rename(working / "resources", destination)
    return manifest


def _prepare_resource_snapshot(directory: Path, spec: dict, *, deadline: float, byte_limit: int,
                               offline: bool, pilot: Path | None, input_run: Path | None,
                               frozen_from: Path | None) -> dict:
    """准备输入、创新预审核资源或经过验证的 Pilot 文件副本。"""
    config = spec["generated_plan"]
    validate_artifact("generated_plan", config)
    task_path = input_run / "task.yaml" if input_run else None
    task = load_task(task_path) if task_path and task_path.is_file() else {}
    declared = task.get("dataset_input")
    dataset = config["dataset"]
    validate_dataset_source(dataset, declared and declared["format"])
    snapshot_path = input_run / "plan" / "dataset_constraints.json" if input_run else None
    if snapshot_path and snapshot_path.is_file():
        snapshot = read_json(snapshot_path)
        if snapshot.get("offline"):
            offline = True
        _verify_dataset_binding(spec, task, snapshot)
    elif dataset.get("source_metadata", {}).get("constraints_sha256") and (input_run or
            dataset["source_metadata"].get("provenance") in {"USER_EXPLICIT_URL", "USER_LOCAL_FILE"}):
        raise ValueError("CONSTRAINT_CONFLICT · 找不到执行所需的用户约束快照")
    folder = directory / "resources"
    (folder / "assets").mkdir(parents=True)
    if pilot is not None:
        manifest = read_json(pilot / "resources/manifest.json")
        verify_resources(pilot, manifest)
        if manifest.get("dataset", {}).get("dataset_binding_sha256") not in (None, dataset_digest(dataset)):
            raise ValueError("CONSTRAINT_CONFLICT · Confirmation 的数据计划与 Pilot 不一致")
        if audit := manifest.get("dataset_audit"):
            audit.setdefault("run_id", pilot.name)
        if sum(item["bytes"] for item in manifest["files"]) > byte_limit:
            raise ValueError("冻结实验资源超过当前容量预算")
        for item in manifest["files"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("确认实验复制资源超时")
            shutil.copyfile(pilot / "resources" / item["path"], folder / item["path"])
        if manifest.get("dataset_audit") and manifest["dataset_audit"].get("scope") != "research":
            manifest["dataset_audit"].setdefault("run_id", pilot.name)
    elif frozen_from is not None:
        manifest = _copy_frozen_resources(directory, spec, frozen_from, deadline)
    else:
        requested = [(config["dataset"], "dataset")] + [
            (asset, f"assets/{asset['name']}") for asset in config.get("assets", [])
        ]
        if len({name.casefold() for _, name in requested}) != len(requested):
            raise ValueError("实验资产文件名重复")
        raw = os.environ.get("SCIENTIST_RESOURCE_ROOT")
        root = Path(raw).expanduser().resolve() if raw else None
        files = []
        for resource, relative in requested:
            record = _prepare_file(resource, folder / relative, root, byte_limit, deadline, offline,
                                   input_run=input_run, declared=declared, is_dataset=relative == "dataset")
            byte_limit -= record["bytes"]
            files.append({"path": relative, **record})
        dataset = files[0].pop("dataset")
        manifest = {"files": files, "dataset": dataset}
    verify_resources(directory, manifest)
    write_json_atomic(folder / "manifest.json", manifest)
    return manifest


def _verify_dataset_binding(spec: dict, task: dict, snapshot: dict) -> None:
    """资源准备和确认前重新核对 PLAN 冻结的用户边界。"""
    from .dataset_providers import license_key, match_evidence
    from .dataset_resolver import dataset_request

    dataset = spec["generated_plan"]["dataset"]
    metadata = dataset.get("source_metadata", {})
    if snapshot["task_sha256"] != task_dataset_digest(task):
        raise ValueError("CONSTRAINT_CONFLICT · 用户原始任务已变更")
    if metadata.get("constraints_sha256") != dataset_digest(snapshot):
        raise ValueError("CONSTRAINT_CONFLICT · 来源没有绑定用户数据约束")
    request = dataset_request(spec, task, snapshot)
    source = dataset["source"]
    if request["constraint_status"]:
        raise ValueError(request["constraint_status"] + " · 无法准备有未决约束的数据")
    if request["source_lock"] and source != request["source_lock"]:
        raise ValueError("SOURCE_LOCK_MISMATCH · 数据源与原始来源锁不一致")
    if (request["revision"] and dataset.get("revision") != request["revision"]
            or request["sha256"] and dataset.get("sha256") != request["sha256"]
            or request["file_name"] and request["file_name"] not in (
                dataset.get("container_member"), metadata.get("file_name"), Path(urlsplit(source).path).name)):
        raise ValueError("SOURCE_LOCK_MISMATCH · 版本、文件名或校验和已变更")
    provenance = metadata.get("provenance")
    explicit = "USER_EXPLICIT_URL" if request["url"] else "USER_LOCAL_FILE" if request["source_lock"] else None
    if (provenance in {"USER_EXPLICIT_URL", "USER_LOCAL_FILE"} and provenance != explicit
            or explicit and provenance != explicit or provenance == "LEGACY_FROZEN"):
        raise ValueError("CONSTRAINT_CONFLICT · 来源归属与用户原文不一致")
    provider = metadata.get("provider")
    row = {**metadata, "provider": provider, "name": dataset["ref"]}
    if (metadata.get("canonical_dataset_id") in request["excluded_identities"]
            or request["identities"] and not any(match_evidence(identity, row)["confidence"] == 1.0
                                                 for identity in request["identities"])
            or provider in request["excluded_providers"]
            or request["required_providers"] and provider not in request["required_providers"]):
        raise ValueError("IDENTITY_MISMATCH · 数据身份或平台不满足用户约束")
    target = request["target"]
    if target:
        target = metadata.get("equivalence", {}).get("field_mapping", {}).get(target, target)
    if (target and dataset.get("target") != target
            or request["required_format"] and dataset["format"] != request["required_format"]):
        raise ValueError("CONSTRAINT_CONFLICT · 格式或目标字段与用户要求不符")
    wanted = request["license_requirement"]
    if wanted and (metadata.get("license_status") != "VERIFIED" or
                   wanted != "open" and license_key(dataset.get("license")) != license_key(wanted)):
        raise ValueError("LICENSE_REQUIREMENT_UNMET · 数据许可证不满足用户约束")


def generated_contract_sha256(config: dict) -> str:
    """计算数据审计所绑定的完整生成式实验契约哈希。"""
    data = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def matches_audited_resources(root: Path, manifest: dict, config: dict, hypothesis_id: str) -> bool:
    """在评价协议只修改指标时复用原始 PLAN 的数据和资源绑定。"""
    expected = manifest.get("dataset_contract_sha256")
    if expected == generated_contract_sha256(config):
        return True
    plan_path = root / "plan" / "research_plan.v1.json"
    if root.name == "preflight" and root.parent.name == hypothesis_id:
        plan_path = root.parent.parent / "plan" / "research_plan.v1.json"
    if not plan_path.is_file():
        return False
    for item in read_json(plan_path)["hypotheses"]:
        previous = item.get("generated_plan")
        if item.get("hypothesis_id") == hypothesis_id and previous:
            return (generated_contract_sha256(previous) == expected
                    and {k: v for k, v in previous.items() if k != "metrics"}
                    == {k: v for k, v in config.items() if k != "metrics"})
    return False


def _copy_frozen_resources(directory: Path, spec: dict, source: Path, deadline: float) -> dict:
    """把创新阶段已审核的资源复制进 Pilot 快照并核对数据契约。"""
    source = Path(source).resolve()
    manifest = read_json(source / "resources" / "manifest.json")
    verify_resources(source, manifest)
    config = spec["generated_plan"]
    if (not matches_audited_resources(source, manifest, config, spec.get("hypothesis_id"))
            or manifest.get("dataset_audit", {}).get("hypothesis_id") != spec.get("hypothesis_id")
            or manifest.get("dataset_audit", {}).get("artifact_state") != "APPROVED"
            or manifest.get("dataset_audit", {}).get("feasibility", {}).get("verdict") != "SUITABLE"):
        raise ValueError("创新阶段数据审计与当前实验假设或数据契约不匹配")
    for item in manifest["files"]:
        if time.monotonic() >= deadline:
            raise TimeoutError("已审核实验资源复制超时")
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("已审核资源清单含无效路径")
        original = (source / "resources" / relative).resolve()
        if not original.is_relative_to((source / "resources").resolve()) or not original.is_file():
            raise ValueError("已审核资源离开冻结目录")
        destination = directory / "resources" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, destination)
    verify_resources(directory, manifest)
    return manifest


def _prepare_file(resource: dict, destination: Path, root: Path | None, limit: int,
                  deadline: float, offline: bool, *, input_run: Path | None, declared: dict | None,
                  is_dataset: bool = False) -> dict:
    """流式准备资源，内容、大小和摘要同时通过后才发布到冻结目录。"""
    errors = []
    for source in [resource["source"], *resource.get("fallback_sources", [])]:
        if offline and source.startswith("https://"):
            errors.append("离线约束禁止下载")
            continue
        archive = is_dataset and resource.get("container_format") == "zip"
        try:
            with TemporaryDirectory(dir=destination.parent, prefix=".resource-") as temporary:
                scratch = Path(temporary)
                downloaded = scratch / "download"
                expected = resource.get("sha256")
                if source == "input:dataset":
                    if declared is None or input_run is None:
                        raise ValueError("任务未绑定本地数据")
                    count = _fetch("local:dataset", downloaded, (input_run / "inputs").resolve(), limit, deadline)
                    expected = declared["sha256"]
                elif source.startswith("builtin:"):
                    count = _write_builtin(source.removeprefix("builtin:"), downloaded, limit, deadline)
                else:
                    count = _fetch(source, downloaded, root, limit, deadline,
                                   public_dataset=is_dataset and source.startswith("https://"), archive=archive,
                                   allowed_host=resource.get("source_metadata", {}).get("allowed_host"))
                if is_dataset and resource.get("size_bytes") not in (None, count):
                    raise ValueError("下载大小与来源探测记录不一致")
                raw_hash = sha256_file(downloaded)
                if expected and expected.lower() != raw_hash:
                    raise ValueError("CHECKSUM_MISMATCH · 资源校验和不匹配")
                expected_md5 = resource.get("source_metadata", {}).get("md5")
                if expected_md5 and re.fullmatch(r"[0-9a-fA-F]{32}", expected_md5):
                    checksum = hashlib.md5(usedforsecurity=False)
                    with downloaded.open("rb") as handle:
                        while chunk := handle.read(64 * 1024):
                            checksum.update(chunk)
                    if checksum.hexdigest() != expected_md5.lower():
                        raise ValueError("CHECKSUM_MISMATCH · 平台文件校验和不匹配")
                prepared = downloaded
                if archive:
                    prepared = scratch / "prepared"
                    extract_zip(downloaded, prepared, resource["container_member"], limit, deadline)
                info = inspect_dataset(prepared, resource, deadline) if is_dataset else None
                digest = sha256_file(prepared) if archive else raw_hash
                size = prepared.stat().st_size
                dataset_record = _dataset_manifest(resource, source, info, raw_hash, digest, count) if is_dataset else None
                os.replace(prepared, destination)
        except (BadZipFile, csv.Error, HTTPException, OSError, ValueError, NotImplementedError) as exc:
            if isinstance(exc, TimeoutError) and time.monotonic() >= deadline:
                raise
            error = (f"DOWNLOAD_FAILED · HTTP {exc.code}" if isinstance(exc, HTTPError) else "DOWNLOAD_FAILED · 网络连接失败"
                     if isinstance(exc, URLError) else str(exc))
            errors.append(error)
            continue
        return {"source": source, "revision": resource.get("revision"), "license": resource.get("license"),
                "sha256": digest, "bytes": size,
                **({"downloaded_at": now_iso()} if is_dataset and source.startswith("https://") else {}),
                **({"dataset": dataset_record} if dataset_record is not None else {})}
    raise ValueError(f"无法准备资源 {destination.name} · " + "；".join(errors))


def _dataset_manifest(resource: dict, source: str, facts: dict, raw_hash: str, digest: str, count: int) -> dict:
    """将研究要求、平台元数据与实际读取结果绑定到同一数据清单。"""
    metadata = dict(resource.get("source_metadata", {}))
    if source.startswith("builtin:"):
        from .dataset_catalog import find_datasets
        from .dataset_resolver import builtin_equivalence

        ref = source.removeprefix("builtin:")
        row, = find_datasets(ref)
        metadata.setdefault("canonical_dataset_id", row["canonical_id"])
        metadata.setdefault("provider", "sklearn")
        metadata.setdefault("provider_dataset_id", ref)
        metadata.setdefault("landing_page", row["source_page"])
        metadata.setdefault("doi", row["doi"])
        metadata.setdefault("target_classes", row.get("target_classes", {}))
        metadata.setdefault("license_status", row["license_status"])
        metadata.setdefault("license", row["license"])
        if (claimed := metadata.get("equivalence")) and claimed.get("verification_status") == "VERIFIED":
            actual = builtin_equivalence(ref)
            if actual != claimed:
                raise ValueError("VERIFICATION_FAILED · 实际内置表示与已验证表示不一致")
            metadata["equivalence"] = {**claimed, "representation_artifact_sha256": digest,
                                       "downloaded_artifact_sha256": raw_hash}
    license_state = metadata.get("license_status", "LICENSE_UNVERIFIED")
    if license_status(resource.get("license") or metadata.get("license")) == "LICENSE_RESTRICTED":
        license_state = "LICENSE_RESTRICTED"
    provenance = metadata.get("provenance")
    if provenance and license_state == "VERIFIED" and (not metadata.get("license_evidence")
            or license_status(resource.get("license") or metadata.get("license")) != "VERIFIED"):
        license_state = "LICENSE_UNVERIFIED"
    if provenance and license_state == "LICENSE_UNVERIFIED" and provenance not in {
            "USER_EXPLICIT_URL", "USER_LOCAL_FILE", "LEGACY_FROZEN"}:
        raise ValueError("LICENSE_UNVERIFIED · 自动来源需要可核验的许可证")
    warnings = set(metadata.get("warnings", []))
    if license_state == "LICENSE_UNVERIFIED":
        warnings.add(license_state)
    if license_state == "LICENSE_RESTRICTED":
        raise ValueError("LICENSE_RESTRICTED · 数据使用许可不符合实验要求")
    schema = _dataset_columns(resource, facts["column_names"], metadata.get("fields", []))
    if metadata.get("constraints_sha256") and schema["schema_issues"]:
        raise ValueError("；".join(schema["schema_issues"]))
    return {
        **metadata, **facts, **schema, "provenance": provenance or "LEGACY_FROZEN",
        "requested_ref": metadata.get("requested_ref", resource["ref"]),
        "canonical_dataset_id": metadata.get("canonical_dataset_id"),
        "source_url": source, "provider_version": resource.get("revision"),
        "license": resource.get("license") or metadata.get("license"), "license_status": license_state,
        "warnings": sorted(warnings), "format": resource["format"],
        "target_column": resource.get("target"),
        "source_sha256": raw_hash, "normalized_sha256": digest, "source_bytes": count,
        "downloaded_artifact_sha256": raw_hash if source.startswith("https://") else None,
        "representation_artifact_sha256": digest, "dataset_binding_sha256": dataset_digest(resource),
        "container_format": resource.get("container_format"), "container_member": resource.get("container_member"),
        "retrieved_at": now_iso(),
    }


def _dataset_columns(dataset: dict, actual: list[str], declared: list[dict]) -> dict:
    """核对实际字段和平台角色，给审核与执行提供同一组输入范围。"""
    official = {row["name"]: row for row in declared}
    target = dataset.get("target")
    ids, features, fields, issues = [], [], [], []
    missing = sorted(official.keys() - set(actual))
    if missing:
        issues.append("DATA_SCHEMA_INVALID · 官方字段缺失 " + "、".join(missing[:20]))
    official_targets = {name for name, row in official.items() if row["role"] == "target"}
    if len(official_targets) > 1 and target not in official_targets:
        issues.append("AMBIGUOUS · 多个官方目标列中没有选择实验目标")
    if target and (target not in actual or official_targets and target not in official_targets):
        issues.append("DATA_SCHEMA_INVALID · 目标列与实际字段或官方定义冲突")
    for name in actual:
        field = official.get(name)
        if field:
            role = field["role"]
        elif name == target:
            role = "target"
        else:
            role = "id" if _identifier_column(name) else "feature"
        fields.append({"name": name, **(field or {}), "role": role,
                       "role_source": "OFFICIAL" if field else "INFERRED"})
        if role == "id":
            ids.append(name)
        elif role in {"feature", "unknown"} and name != target:
            features.append(name)
    selected = dataset.get("features")
    resolved = _resolve_columns(selected, actual) if selected else None
    if resolved and not resolved <= set(features):
        issues.append("DATA_SCHEMA_INVALID · 指定特征包含标识、目标或元数据列")
    if selected and resolved is None:
        # 旧的内置 feature_N 计划仍可继续，具体转换在 load_rows 执行。
        if not dataset["source"].startswith("builtin:") or not all(re.fullmatch(r"feature_\d+", name) for name in selected):
            issues.append("DATA_SCHEMA_INVALID · 缺少协议指定的特征")
    return {"fields": fields, "id_columns": ids, "feature_columns": features, "schema_issues": issues}


def _write_builtin(ref: str, destination: Path, limit: int, deadline: float) -> int:
    """用 sklearn 登记加载器保留原始特征名和可重复的 CSV 序列化。"""
    dataset = load_dataset_bundle(ref)
    names = list(dataset.feature_names)
    with destination.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow([*names, "target"])
        for row, target in zip(dataset.data.tolist(), dataset.target.tolist(), strict=True):
            if time.monotonic() >= deadline:
                raise TimeoutError("内置数据准备超时")
            writer.writerow([*row, target])
            if handle.tell() > limit:
                raise ValueError("内置数据超过文件容量额度")
    return destination.stat().st_size


def verify_resources(directory: Path, manifest: dict) -> None:
    """校验实际保存的数据和资产与清单一致。"""
    folder = (directory / "resources").resolve()
    for resource in manifest["files"]:
        path = (folder / resource["path"]).resolve()
        if (not path.is_relative_to(folder) or not path.is_file() or sha256_file(path) != resource["sha256"]
                or resource.get("bytes") not in (None, path.stat().st_size)):
            raise ValueError("实验资源已更改")
        if (resource["path"] == "dataset" and manifest.get("dataset")
                and manifest["dataset"].get("normalized_sha256", resource["sha256"]) != resource["sha256"]):
            raise ValueError("数据来源清单与实际冻结的数据摘要不一致")


def load_rows(directory: Path, config: dict) -> tuple[list[dict], list | None, dict]:
    """解析结构化样本，移除留出特征中的目标字段。"""
    dataset = config["dataset"]
    rows = list(records(directory / "resources/dataset", dataset))
    kind, target = config["task_type"], dataset.get("target")
    if kind != "clustering" and target is None:
        raise ValueError("监督任务需要目标字段")
    if not isinstance(rows, list) or len(rows) < 12 or any(
        not isinstance(row, dict) or (target is not None and target not in row) for row in rows
    ):
        raise ValueError("数据应至少有 12 条记录，并含协议指定的字段")
    if dataset.get("max_rows", len(rows)) < len(rows):
        indexes = sorted(random.Random(2026).sample(range(len(rows)), dataset["max_rows"]))
        rows = [rows[index] for index in indexes]
    names = dataset.get("features")
    actual_names = list(rows[0])
    builtin_legacy_columns = dataset["source"].startswith("builtin:") and names and all(
        re.fullmatch(r"feature_\d+", name) for name in names
    ) and not any(name in actual_names for name in names)
    if builtin_legacy_columns:
        feature_names = [name for name in actual_names if name != target]
        names = [feature_names[int(name.split("_")[-1])] if int(name.split("_")[-1]) < len(feature_names)
                 else name for name in names]
    resolved_names = _resolve_columns(names, actual_names) if names else None
    manifest_path = directory / "resources/manifest.json"
    snapshot = read_json(manifest_path).get("dataset", {}) if manifest_path.is_file() else {}
    schema = snapshot or _dataset_columns(dataset, actual_names, dataset.get("source_metadata", {}).get("fields", []))
    if schema.get("schema_issues"):
        raise ValueError("；".join(schema["schema_issues"]))
    restricted = {row["name"] for row in schema.get("fields", [])
                  if row["role"] in {"id", "metadata", "ignore", "target"}}
    if resolved_names and restricted.intersection(resolved_names):
        raise ValueError("DATA_SCHEMA_INVALID · 指定的输入包含 ID、目标或排除字段")
    if names and (target in names or resolved_names is None):
        raise ValueError("数据缺少指定特征列，或特征包含目标字段")
    if names is None:
        excluded = {key for key in rows[0]
                    if _identifier_column(key) or all(row.get(key) in (None, "") for row in rows)}
    else:
        excluded = set()
    features = [{key: value for key, value in row.items()
                 if key != target and key not in excluded and key not in restricted and (not names or key in resolved_names)}
                for row in rows]
    if any(not row for row in features):
        raise ValueError("数据记录缺少输入特征")
    targets = [row[target] for row in rows] if target else None
    labels = {}
    if kind == "clustering":
        columns = sorted(features[0])
        if any(set(row) != set(columns) or any(type(value) not in (int, float) or not math.isfinite(value)
                                             for value in row.values()) for row in features):
            raise ValueError("聚类要求一致的有限数值特征列")
        features = [{name: row[name] for name in columns} for row in features]
    if kind == "clustering" and targets is not None and any(
        type(label) not in (str, int, float) or (isinstance(label, str) and not label.strip()) for label in targets
    ):
        raise ValueError("外部聚类评价要求完整的数值或文本参考标签")
    if kind == "classification" or (kind == "clustering" and targets is not None):
        names = [json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) for value in targets]
        labels = {name: index for index, name in enumerate(sorted(set(names)))}
        if kind == "classification" and len(labels) < 2:
            raise ValueError("分类数据至少需要两个类别")
        targets = [labels[name] for name in names]
    elif kind == "regression":
        targets = [float(target) for target in targets]
    json.dumps(features, allow_nan=False)
    json.dumps(targets, allow_nan=False)
    return features, targets, labels


def _identifier_column(name: str) -> bool:
    """识别常见记录编号列，避免在未显式声明时作为模型特征。"""
    normalized = "".join(char for char in name.casefold() if char.isalnum())
    return normalized in {"id", "index", "rowid", "recordid", "sampleid", "patientid"}


def _resolve_columns(requested: list[str], available) -> set[str] | None:
    """解析数据列声明，允许唯一的大小写与标点分隔符差异。"""
    normalized = {}
    for name in available:
        key = "".join(char for char in name.casefold() if char.isalnum())
        normalized.setdefault(key, []).append(name)
    resolved = set()
    for name in requested:
        if name in available:
            resolved.add(name)
            continue
        key = "".join(char for char in name.casefold() if char.isalnum())
        matches = normalized.get(key, [])
        if len(matches) != 1:
            return None
        resolved.add(matches[0])
    return resolved


def split_rows(targets, kind: str, seed: int, classification: bool, *, min_evaluation_rows: int = 1) -> tuple[list[int], list[int]]:
    """划分独立确认集，每个种子为两组训练准备相同划分。"""
    groups = {}
    for index, target in enumerate(targets):
        groups.setdefault(target if classification else 0, []).append(index)
    train, evaluation = [], []
    for indexes in groups.values():
        random.Random(2026).shuffle(indexes)
        if len(indexes) < 3 and classification:
            raise ValueError("分层实验每个类别至少需要 3 条样本")
        width = max(min_evaluation_rows, len(indexes) // 5)
        confirmation, development = indexes[:width], indexes[width:]
        random.Random(seed).shuffle(development)
        train.extend(development[width:])
        evaluation.extend(development[:width] if kind == "PILOT" else confirmation)
    return sorted(train), sorted(evaluation)


def scale_experiment_split(spec: dict, seed: int, train: list[int], evaluation: list[int], *,
                           strata=None, min_train: int = 2, min_evaluation: int = 1
                           ) -> tuple[list[int], list[int], dict]:
    """在已有开发划分内缩小 Pilot，记录目标、实际规模以及扩大样本的原因。"""
    fraction = spec.get("pilot_sample_fraction")
    if fraction is None:
        return train, evaluation, {}
    counts = {"full_train_rows": len(train), "full_evaluation_rows": len(evaluation)}
    if spec["experiment_kind"] == "PILOT":
        counts.update(target_fraction=fraction, adjustments=[])
        rng = random.Random(seed)
        for name, indexes, minimum, min_per_class in (
            ("train", train, min_train, 2), ("evaluation", evaluation, min_evaluation, 1),
        ):
            target = math.ceil(len(indexes) * fraction)
            chosen = _pilot_subset(indexes, target, minimum, strata, min_per_class, rng)
            if len(chosen) > target:
                counts["adjustments"].append(
                    f"{name} 的比例目标为 {target} 条，为保留类别覆盖或满足最小样本数使用 {len(chosen)} 条"
                )
            if name == "train":
                train = chosen
            else:
                evaluation = chosen
    counts.update(train_rows=len(train), evaluation_rows=len(evaluation))
    return train, evaluation, counts


def _pilot_subset(indexes, target, minimum, strata, min_per_class, rng) -> list[int]:
    """保留每个类别的最小数量，再按原类别占比填满目标样本数。"""
    if strata is None:
        return sorted(rng.sample(indexes, min(len(indexes), max(target, minimum))))
    groups = {}
    for index in sorted(indexes):
        groups.setdefault(strata[index], []).append(index)
    quotas = {label: min(min_per_class, len(group)) for label, group in groups.items()}
    desired = min(len(indexes), max(target, minimum, sum(quotas.values())))
    for _ in range(desired - sum(quotas.values())):
        label = max((label for label in groups if quotas[label] < len(groups[label])),
                    key=lambda label: desired * len(groups[label]) / len(indexes) - quotas[label])
        quotas[label] += 1
    return sorted(index for label, group in groups.items() for index in rng.sample(group, quotas[label]))
