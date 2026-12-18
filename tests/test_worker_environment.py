"""实验依赖环境选择、版本核对与统一环境目录的管理。"""
from __future__ import annotations

import sys
from pathlib import Path
import subprocess

import pytest

from scientist_core.research.resources import runtime_capacity_problems
from scientist_core.research.worker_environment import (
    EnvironmentUnavailable, normalize_import_package, prepare_worker_environment,
    spec_environment_requirements, _venv_interpreter,
)


def _spec(packages, requirements=None, python=None):
    config = {"packages": list(packages)}
    environment = {}
    if requirements:
        environment["requirements"] = list(requirements)
    if python:
        environment["python"] = python
    if environment:
        config["environment"] = environment
    return {"generated_plan": config}


def test_reuses_current_environment_when_it_satisfies_imports(tmp_path, monkeypatch):
    """已有项目环境满足要求时直接复用，不创建新环境目录。"""
    root = tmp_path / "environments"
    monkeypatch.setenv("SCIENTIST_ENVIRONMENT_ROOT", str(root))
    environment, interpreter = prepare_worker_environment(_spec(["numpy"]))
    assert interpreter.resolve() == Path(sys.executable).resolve()
    assert environment["environment_id"] == "existing"
    assert environment["imports"] == ["numpy"]
    assert not root.exists()


def test_offline_missing_dependency_is_reported_without_creating_environment(tmp_path, monkeypatch):
    """离线且现有环境缺少依赖时明确报告，不联网、不留下半成品环境。"""
    root = tmp_path / "environments"
    monkeypatch.setenv("SCIENTIST_ENVIRONMENT_ROOT", str(root))
    with pytest.raises(EnvironmentUnavailable, match="离线"):
        prepare_worker_environment(_spec(["definitely_missing_package_xyz"]), offline=True)
    assert not root.exists()


def test_version_constraint_must_be_satisfied_before_reuse(tmp_path, monkeypatch):
    """仅安装同名包不够，版本上限也必须满足。"""
    root = tmp_path / "environments"
    monkeypatch.setenv("SCIENTIST_ENVIRONMENT_ROOT", str(root))
    with pytest.raises(EnvironmentUnavailable):
        prepare_worker_environment(_spec(["numpy"], ["numpy>=9999.0"]), offline=True)


def test_package_specs_become_imports_and_requirements():
    """带版本约束的依赖声明同时产生导入许可和安装约束。"""
    imports, requirements, python = spec_environment_requirements(
        _spec(["ctgan>=0.10", "numpy"], ["torch>=2.0"], ">=3.10"))
    assert imports == ["ctgan", "numpy", "torch"]
    assert sorted(requirements) == ["ctgan>=0.10", "torch>=2.0"]
    assert python == ">=3.10"
    collected = []
    assert normalize_import_package("imbalanced-learn", collected) == "imblearn"
    assert collected == []


def test_planner_keeps_version_constraints_while_normalizing_imports():
    """Planner 把发行名映射为导入名时不能丢掉版本约束。"""
    from scientist_core.research.planner import _normalize_import_packages

    requirements = []
    assert _normalize_import_packages(["scikit-learn>=1.4", "numpy"], requirements) == ["sklearn", "numpy"]
    assert requirements == ["scikit-learn>=1.4"]


def test_runtime_capacity_rejects_unavailable_hardware():
    """实际宿主容量不足时在运行前给出确定性资源原因。"""
    problems = runtime_capacity_problems({"cpu_cores": 10 ** 6, "memory_gb": 10 ** 6,
                                          "disk_gb": 0, "gpu": "required"})
    assert any("CPU" in problem for problem in problems)
    assert any("内存" in problem for problem in problems)
    assert any("GPU" in problem for problem in problems)


def test_creates_one_managed_environment_and_reuses_it(tmp_path, monkeypatch):
    """缺失依赖时在统一目录构建一次环境，后续实验复用同一冻结环境。"""
    import scientist_core.research.worker_environment as module

    root = tmp_path / "environments"
    monkeypatch.setenv("SCIENTIST_ENVIRONMENT_ROOT", str(root))
    calls = {"install": 0}

    def fake_probe(interpreter, imports, distributions, deadline):
        if Path(interpreter).resolve() == Path(sys.executable).resolve():
            return {"python": "3.12.0", "platform": "test", "executable": str(interpreter),
                    "prefix": "", "imports": {name: False for name in imports},
                    "versions": {name: {} for name in imports},
                    "distributions": {name: None for name in distributions}}
        return {"python": "3.12.0", "platform": "test", "executable": str(interpreter),
                "prefix": "", "imports": {name: True for name in imports},
                "versions": {name: {"fake-pkg": "1.2.3"} for name in imports},
                "distributions": {name: "1.2.3" for name in distributions}}

    def fake_run(command, deadline, *, cwd=None):
        if "venv" in command:
            interpreter = _venv_interpreter(Path(command[-1]))
            interpreter.parent.mkdir(parents=True, exist_ok=True)
            interpreter.write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")
        if "install" in command:
            calls["install"] += 1
            return subprocess.CompletedProcess(command, 0, "", "")
        if "freeze" in command:
            return subprocess.CompletedProcess(command, 0, "fake-pkg==1.2.3\n", "")
        raise AssertionError(command)

    monkeypatch.setattr(module, "_probe_environment", fake_probe)
    monkeypatch.setattr(module, "_run", fake_run)
    spec = _spec(["fake_pkg"], ["fake_pkg>=1.0"])
    environment, interpreter = prepare_worker_environment(spec)
    assert interpreter.resolve() != Path(sys.executable).resolve()
    assert environment["environment_id"].startswith("env-fake_pkg-")
    assert environment["lock_sha256"]
    environment_dir = interpreter.parent.parent.parent
    assert (environment_dir / "requirements.txt").is_file()
    assert (environment_dir / "requirements.lock.txt").read_text(encoding="utf-8") == "fake-pkg==1.2.3\n"
    assert (root / "index.json").is_file()
    assert calls["install"] == 1

    reused, second = prepare_worker_environment(spec)
    assert second.resolve() == interpreter.resolve()
    assert reused["lock_sha256"] == environment["lock_sha256"]
    assert calls["install"] == 1
    assert len(list(root.glob("env-*"))) == 1
