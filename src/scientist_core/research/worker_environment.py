"""为通用 Worker 选择已有 Python 环境或构建受管理的独立虚拟环境。"""
from __future__ import annotations

import hashlib
from importlib.metadata import packages_distributions
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import mkdtemp
import time

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from ..contracts.loader import ContractError, now_iso, read_yaml, sha256_file, write_json_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[3]
KNOWN_DISTRIBUTION_IMPORTS = {
    "beautifulsoup4": "bs4", "imbalanced-learn": "imblearn", "pillow": "PIL",
    "pyyaml": "yaml", "scikit-learn": "sklearn", "sentence-transformers": "sentence_transformers",
    "opencv-python": "cv2", "torch": "torch", "tensorflow": "tensorflow",
}
IMPORTS_TO_DISTRIBUTIONS = {
    "sklearn": "scikit-learn", "imblearn": "imbalanced-learn", "PIL": "pillow",
    "yaml": "PyYAML", "bs4": "beautifulsoup4", "cv2": "opencv-python",
    "sentence_transformers": "sentence-transformers",
}


class EnvironmentUnavailable(RuntimeError):
    """依赖环境无法复用、构建或冻结，实验不能开始训练。"""


def _normalized_distribution(name: str) -> str:
    """按 PEP 503 归一化发行包名。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def _environment_root() -> Path:
    """统一保存新增实验环境的根目录，可由环境变量或 runtime.yaml 覆盖。"""
    try:
        runtime = read_yaml(PROJECT_ROOT / "configs" / "runtime.yaml")
    except ContractError:
        runtime = {}
    configured = os.environ.get("SCIENTIST_ENVIRONMENT_ROOT") or runtime.get(
        "environment_root", "environments")
    path = Path(str(configured)).expanduser()
    return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()


def _installed_reverse_mapping() -> dict[str, set[str]]:
    """从当前进程可见的发行包元数据建立 发行名 -> 导入模块 映射。"""
    reverse: dict[str, set[str]] = {}
    try:
        mapping = packages_distributions()
    except Exception:
        mapping = {}
    for module, distributions in mapping.items():
        for distribution in distributions:
            reverse.setdefault(_normalized_distribution(distribution), set()).add(module.split(".")[0])
    return reverse


def _preferred_module(modules: set[str] | list[str]) -> str | None:
    """优先选择公开的顶层模块名，避免下划线内部模块被误当作入口。"""
    public = sorted(name for name in modules if not name.startswith("_"))
    return public[0] if public else (sorted(modules)[0] if modules else None)


def distribution_imports(distribution: str) -> list[str]:
    """把发行包名映射到可能导入的顶层模块名。"""
    normalized = _normalized_distribution(distribution)
    modules = _installed_reverse_mapping().get(normalized)
    if modules:
        preferred = _preferred_module(modules)
        return [preferred] if preferred else []
    known = KNOWN_DISTRIBUTION_IMPORTS.get(normalized)
    if known:
        return [known]
    module = re.sub(r"[-.]+", "_", distribution).lower()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", module):
        raise ContractError(f"依赖 {distribution} 没有可用的 Python 导入名")
    return [module]


def distribution_for_import(module: str) -> str:
    """为一处 import 找到用于 pip 安装的发行包名。"""
    top = module.split(".")[0]
    try:
        mapping = packages_distributions()
    except Exception:
        mapping = {}
    distributions = mapping.get(top)
    if distributions:
        return sorted(distributions)[0]
    if top in IMPORTS_TO_DISTRIBUTIONS:
        return IMPORTS_TO_DISTRIBUTIONS[top]
    return top


def _looks_like_requirement(package: str) -> bool:
    """是否携带版本约束、extras 或环境标记。"""
    return bool(re.search(r"[<>=!~;\[\s]", package))


def normalize_import_package(package: str, requirements: list[str] | None = None) -> str:
    """把导入名或带约束的发行名统一为导入名；后者同时登记到 requirements。"""
    if not isinstance(package, str) or not package.strip():
        raise ContractError("依赖声明须是非空字符串")
    package = package.strip()
    if _looks_like_requirement(package):
        try:
            requirement = Requirement(package)
        except InvalidRequirement as exc:
            raise ContractError(f"依赖声明无法解析：{package}") from exc
        import_name = distribution_imports(requirement.name)[0]
        if requirements is not None:
            requirements.append(str(requirement))
        return import_name
    normalized = package.lower().replace("_", "-")
    module = _installed_reverse_mapping().get(normalized)
    if module:
        preferred = _preferred_module(module)
        if preferred:
            return preferred
    known = KNOWN_DISTRIBUTION_IMPORTS.get(normalized)
    if known:
        return known
    module = package.replace("-", "_")
    if module.count(".") > 1 or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*\.[A-Za-z][A-Za-z0-9_]*", module):
        module = module.split(".", 1)[0]
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", module):
        raise ContractError(f"依赖 {package} 没有可用的 Python 导入名")
    return module


def spec_environment_requirements(spec: dict) -> tuple[list[str], list[str], str | None]:
    """从实验清单提取导入名、PEP 508 依赖和 Python 版本约束。"""
    config = spec.get("generated_plan") or {}
    environment = config.get("environment") or {}
    requirements = list(environment.get("requirements") or [])
    imports = []
    for package in config.get("packages") or []:
        imports.append(normalize_import_package(package, requirements))
    for raw in list(requirements):
        try:
            requirement = Requirement(raw)
        except InvalidRequirement as exc:
            raise ContractError(f"环境依赖无法解析：{raw}") from exc
        if requirement.marker and not requirement.marker.evaluate():
            continue
        imports.extend(distribution_imports(requirement.name))
    clean_imports = sorted({item for item in imports
                            if item not in sys.stdlib_module_names and item not in {"builtins"}})
    clean_requirements = list(dict.fromkeys(requirements))
    python = environment.get("python")
    if python is not None and (not isinstance(python, str) or not python.strip()):
        raise ContractError("environment.python 须为 Python 版本约束字符串")
    return clean_imports, clean_requirements, python


def _python_matches(version: str, constraint: str | None) -> bool:
    """核对目标解释器版本是否满足 environment.python。"""
    if not constraint:
        return True
    spec = constraint if constraint[0] in "<>=!~" else f"=={constraint}.*"
    try:
        return SpecifierSet(spec).contains(version, prereleases=True)
    except InvalidSpecifier:
        return False


_PROBE = r"""
import importlib.metadata as metadata
import importlib.util
import json
import platform
import sys
request = json.loads(sys.argv[1])
imports = request.get("imports", [])
distributions = request.get("distributions", [])
try:
    mapping = metadata.packages_distributions()
except Exception:
    mapping = {}
result = {"python": sys.version.split()[0], "platform": platform.platform(),
          "executable": sys.executable, "prefix": sys.prefix,
          "imports": {}, "versions": {}, "distributions": {}}
for name in imports:
    top = name.split(".")[0]
    try:
        result["imports"][name] = importlib.util.find_spec(top) is not None
    except Exception:
        result["imports"][name] = False
    versions = {}
    for dist in mapping.get(top, []):
        try:
            versions[dist] = metadata.version(dist)
        except Exception:
            continue
    result["versions"][name] = versions
for dist in distributions:
    try:
        result["distributions"][dist] = metadata.version(dist)
    except Exception:
        result["distributions"][dist] = None
print(json.dumps(result))
"""


def _probe_environment(interpreter: str, imports: list[str], distributions: list[str],
                       deadline: float) -> dict:
    """在指定解释器中探测导入可用性与发行包版本。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("依赖环境探测时限已用尽")
    request = json.dumps({"imports": imports, "distributions": distributions})
    try:
        result = subprocess.run(
            [str(interpreter), "-I", "-X", "utf8", "-c", _PROBE, request],
            capture_output=True, text=True, timeout=remaining,
            env={key: value for key, value in os.environ.items()
                 if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
                                   "LD_LIBRARY_PATH", "HOME", "USERPROFILE"}},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentUnavailable(f"无法探测 Python 环境 {interpreter} · {exc}") from exc
    if result.returncode:
        raise EnvironmentUnavailable(f"探测 Python 环境失败 {interpreter} · {result.stderr.strip()[-500:]}")
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise EnvironmentUnavailable(f"Python 环境探测输出无效：{interpreter}") from exc


def _satisfied(probe: dict, imports: list[str], requirements: list[str],
               python_constraint: str | None) -> tuple[list[str], list[str]]:
    """返回缺失导入与不满足版本约束的依赖。"""
    if not _python_matches(probe["python"], python_constraint):
        return imports, [f"Python {python_constraint}（当前 {probe['python']}）"]
    missing = [name for name in imports if not probe.get("imports", {}).get(name)]
    version_problems = []
    for raw in requirements:
        requirement = Requirement(raw)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        version = probe.get("distributions", {}).get(requirement.name)
        if version is None:
            version_problems.append(f"{raw}（未安装）")
        elif not requirement.specifier.contains(version, prereleases=True):
            version_problems.append(f"{raw}（当前 {version}）")
    return missing, version_problems


def _environment_id(interpreter: Path, root: Path) -> str:
    """为新旧环境分配稳定标识，输出中没有时间戳等不稳定字段。"""
    resolved = interpreter.resolve()
    try:
        relative = resolved.relative_to(root.resolve())
        return relative.parts[0] if relative.parts else "managed"
    except ValueError:
        pass
    configured = os.environ.get("SCIENTIST_WORKER_PYTHON")
    if configured and resolved == Path(configured).expanduser().resolve():
        return "configured"
    if resolved == Path(sys.executable).resolve():
        return "existing"
    return "external"


def _managed_metadata(interpreter: Path, root: Path) -> dict | None:
    """读取受管理环境保存的 lock 和环境元数据。"""
    try:
        relative = interpreter.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    if not relative.parts:
        return None
    metadata = root / relative.parts[0] / "environment.json"
    if not metadata.is_file():
        return None
    try:
        return json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _candidate_interpreters(root: Path, preferred: str | None) -> list[tuple[Path, str]]:
    """按“已有环境优先”的顺序列出候选解释器。"""
    candidates: list[tuple[Path, str]] = []
    for configured, identifier in ((preferred, "preferred"),
                                   (os.environ.get("SCIENTIST_WORKER_PYTHON"), "configured"),
                                   (sys.executable, "existing")):
        if not configured:
            continue
        path = Path(configured).expanduser().resolve()
        if path.is_file():
            candidates.append((path, identifier))
    if root.is_dir():
        for directory in sorted(root.iterdir()):
            if directory.name.startswith("."):
                continue
            interpreter = _venv_interpreter(directory / "venv")
            if interpreter.is_file():
                candidates.append((interpreter, directory.name))
    unique = {}
    for path, identifier in candidates:
        unique.setdefault(path, (_environment_id(path, root) if identifier in {"preferred", "configured"} else identifier))
    return [(path, identifier) for path, identifier in unique.items()]


def _venv_interpreter(venv: Path) -> Path:
    """返回虚拟环境的 Python 可执行文件。"""
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _environment_record(probe: dict, interpreter: Path, identifier: str, imports: list[str],
                        requirements: list[str], lock_sha256: str | None = None) -> dict:
    """生成写入 worker_environment.json 的稳定环境记录。"""
    return {
        "python": probe["python"], "versions": {
            name: probe.get("versions", {}).get(name, {}) for name in imports},
        "missing": [], "interpreter": str(interpreter.resolve()), "environment_id": identifier,
        "imports": imports, "requirements": sorted(requirements),
        "lock_sha256": lock_sha256,
    }


def _pip_environment() -> dict:
    """只把安装依赖和下载所需的配置传给 pip，不泄露模型 API 凭据。"""
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
               "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE",
               "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL",
               "PIP_TRUSTED_HOST", "PIP_CERT", "PIP_CLIENT_CERT", "PIP_CACHE_DIR",
               "PIP_CONFIG_FILE", "PIP_TIMEOUT", "PIP_PROXY"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(PYTHONUTF8="1", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
    return env


def _run(command: list[str], deadline: float, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """在剩余时限内执行环境准备命令并返回完整结果。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("环境准备时限已用尽")
    return subprocess.run(command, capture_output=True, text=True, timeout=remaining,
                          cwd=cwd, env=_pip_environment())


def _name_and_hash(imports: list[str], requirements: list[str], base_python: str) -> tuple[str, str]:
    """为受管理环境生成可读名称和内容摘要。"""
    payload = {"imports": sorted(imports), "requirements": sorted(requirements), "base": base_python}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    names = []
    for raw in requirements:
        try:
            names.append(Requirement(raw).name)
        except InvalidRequirement:
            continue
    names.extend(distribution_for_import(name) for name in imports)
    words = []
    for name in sorted(set(names)):
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if slug and slug not in words:
            words.append(slug)
    slug = "_".join(words)[:48].strip("_")
    return (f"env-{slug}-{digest[:8]}" if slug else f"env-{digest[:8]}"), digest


def _install_requirements(imports: list[str], requirements: list[str]) -> list[str]:
    """把缺失导入映射到发行包名，并与显式版本约束合并。"""
    install = list(requirements)
    covered = {_normalized_distribution(Requirement(raw).name) for raw in requirements}
    for name in imports:
        distribution = distribution_for_import(name)
        normalized = _normalized_distribution(distribution)
        if normalized not in covered:
            install.append(distribution)
            covered.add(normalized)
    return list(dict.fromkeys(install))


def _write_index(root: Path) -> None:
    """维护环境根目录的概要索引，便于查看和编辑新增环境。"""
    entries = []
    if root.is_dir():
        for directory in sorted(root.iterdir()):
            if directory.name.startswith("."):
                continue
            metadata = directory / "environment.json"
            if metadata.is_file():
                try:
                    entries.append(json.loads(metadata.read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
    write_json_atomic(root / "index.json", {"schema_version": 1, "environments": entries})


def _create_environment(root: Path, base_python: str, imports: list[str], requirements: list[str],
                        python_constraint: str | None, deadline: float, offline: bool) -> tuple[Path, dict]:
    """在统一目录中构建新虚拟环境、安装固定依赖并保存 lock 和元数据。"""
    if offline:
        raise EnvironmentUnavailable(
            "离线约束下现有环境缺少依赖，且不能联网安装 · " + ", ".join(requirements or imports))
    base_probe = _probe_environment(base_python, [], [], deadline)
    if not _python_matches(base_probe["python"], python_constraint):
        raise EnvironmentUnavailable(
            f"基础 Python {base_probe['python']} 不满足 environment.python={python_constraint}；"
            "请配置 SCIENTIST_ENVIRONMENT_PYTHON")
    install = _install_requirements(imports, requirements)
    root.mkdir(parents=True, exist_ok=True)
    name, digest = _name_and_hash(imports, requirements, base_python)
    final = root / name
    if final.is_dir() and (_venv_interpreter(final / "venv")).is_file():
        return final, {"existing": True}
    temporary = Path(mkdtemp(prefix=".creating-", dir=root))
    try:
        venv_dir = temporary / "venv"
        created = _run([base_python, "-m", "venv", str(venv_dir)], deadline)
        if created.returncode:
            raise EnvironmentUnavailable("创建虚拟环境失败 · " + (created.stderr or created.stdout)[-1000:])
        interpreter = _venv_interpreter(venv_dir)
        installed = _run([str(interpreter), "-m", "pip", "install", "--no-input",
                          "--disable-pip-version-check", *install], deadline)
        (temporary / "environment_build.log").write_text(
            installed.stdout + installed.stderr, encoding="utf-8")
        if installed.returncode:
            raise EnvironmentUnavailable(
                "安装实验依赖失败 · " + (installed.stderr or installed.stdout)[-1200:])
        frozen = _run([str(interpreter), "-m", "pip", "freeze"], deadline)
        if frozen.returncode:
            raise EnvironmentUnavailable("冻结环境版本失败 · " + frozen.stderr[-800:])
        lock = frozen.stdout
        (temporary / "requirements.txt").write_text(
            "".join(f"{item}\n" for item in list(dict.fromkeys([*requirements, *install]))),
            encoding="utf-8", newline="\n")
        (temporary / "requirements.lock.txt").write_text(lock, encoding="utf-8", newline="\n")
        lock_hash = sha256_file(temporary / "requirements.lock.txt")
        probe = _probe_environment(str(interpreter), imports,
                                   [Requirement(raw).name for raw in requirements], deadline)
        missing, versions = _satisfied(probe, imports, requirements, python_constraint)
        if missing or versions:
            raise EnvironmentUnavailable(
                "新环境仍未满足依赖 · " + ", ".join([*missing, *versions]))
        metadata = {
            "schema_version": 1, "name": name, "created_at": now_iso(), "base_python": base_python,
            "python": probe["python"], "interpreter": str(interpreter.resolve()),
            "imports": imports, "requirements": sorted(requirements),
            "installed": install, "lock_sha256": lock_hash,
            "environment_digest": digest,
        }
        write_json_atomic(temporary / "environment.json", metadata)
        if final.exists():
            shutil.rmtree(temporary, ignore_errors=True)
            if not _venv_interpreter(final / "venv").is_file():
                raise EnvironmentUnavailable(f"环境目录 {final} 已存在但不可用")
            return final, {"existing": True}
        temporary.replace(final)
        _write_index(root)
        return final, {"existing": False}
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def prepare_worker_environment(spec: dict, deadline: float | None = None, *, offline: bool = False,
                               preferred_interpreter: str | None = None) -> tuple[dict, Path]:
    """优先复用满足要求的已有环境，必要时在统一目录构建并冻结独立环境。"""
    if deadline is None:
        deadline = time.monotonic() + 900
    imports, requirements, python_constraint = spec_environment_requirements(spec)
    root = _environment_root()
    distributions = []
    for raw in requirements:
        try:
            distributions.append(Requirement(raw).name)
        except InvalidRequirement as exc:
            raise ContractError(f"环境依赖无法解析：{raw}") from exc
    failures = []
    for interpreter, identifier in _candidate_interpreters(root, preferred_interpreter):
        try:
            probe = _probe_environment(str(interpreter), imports, distributions, deadline)
        except EnvironmentUnavailable as exc:
            failures.append(str(exc))
            continue
        missing, version_problems = _satisfied(probe, imports, requirements, python_constraint)
        if missing or version_problems:
            failures.append(f"{interpreter} 缺少 {', '.join([*missing, *version_problems])}")
            continue
        metadata = _managed_metadata(interpreter, root)
        lock_hash = metadata.get("lock_sha256") if metadata else None
        return _environment_record(probe, interpreter, identifier, imports, requirements, lock_hash), interpreter
    base_python = (os.environ.get("SCIENTIST_ENVIRONMENT_PYTHON")
                   or sys.executable)
    base_python = str(Path(base_python).expanduser().resolve())
    final, _ = _create_environment(root, base_python, imports, requirements, python_constraint,
                                   deadline, offline)
    interpreter = _venv_interpreter(final / "venv")
    probe = _probe_environment(str(interpreter), imports, distributions, deadline)
    missing, versions = _satisfied(probe, imports, requirements, python_constraint)
    if missing or versions:
        raise EnvironmentUnavailable("环境仍未满足依赖 · " + ", ".join([*missing, *versions]))
    lock_path = final / "requirements.lock.txt"
    lock_hash = sha256_file(lock_path) if lock_path.is_file() else None
    return _environment_record(probe, interpreter, final.name, imports, requirements, lock_hash), interpreter
