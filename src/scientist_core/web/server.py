# -*- coding: utf-8 -*-
"""AI Scientist 本地控制台。

用标准库起一个小型 HTTP 服务，不引入额外依赖：

* 只读 API：run 列表、详情、门禁、文件树、文件内容、技能、配置；
* 少量写 API：从模板/YAML 创建 run、后台运行、resume、产物校验；
* 静态文件：``static/index.html`` / ``app.js`` / ``style.css``。

默认只绑定 ``127.0.0.1``，所有文件访问都被限制在单个 run 目录内。
"""

from __future__ import annotations

import json
import math
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

import yaml

from .. import orchestrator
from ..capabilities import llm
from ..capabilities.skills import list_skills
from ..contracts.loader import (
    ContractError,
    now_iso,
    read_json,
    validate_artifact,
    write_json_atomic,
)
from ..stages.registry import build_registry

PROJECT_ROOT = Path(
    os.environ.get("SCIENTIST_PROJECT_ROOT") or Path(__file__).resolve().parents[3]
).resolve()
STATIC_DIR = Path(__file__).resolve().parent / "static"
RUN_ID_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{3}$")
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
BINARY_SUFFIXES = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".zip",
    ".gz",
    ".npz",
    ".npy",
    ".pt",
    ".pth",
    ".gguf",
    ".safetensors",
    ".pyc",
}
TEXT_SUFFIXES = {
    ".md",
    ".txt",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".py",
    ".log",
    ".csv",
    ".tsv",
    ".sha1",
    ".sha256",
}
PROJECT_TASK_ROOTS = (PROJECT_ROOT / "configs", PROJECT_ROOT / "evals" / "tasks")

# 前端可改的环境变量白名单；不开放任意 env。
SETTING_SPECS: Dict[str, Dict[str, Any]] = {
    "SCIENTIST_LLM_BASE_URL": {"label": "LLM base URL"},
    "SCIENTIST_LLM_MODEL": {"label": "LLM model"},
    "SCIENTIST_LLM_API_KEY": {"label": "LLM API key", "secret": True},
    "SCIENTIST_LLM_API_KEY_FILE": {"label": "LLM key 文件"},
    "SCIENTIST_LLM_TIMEOUT": {"label": "LLM 超时（秒）", "type": "float", "min": 1, "max": 3600},
    "SCIENTIST_LLM_TEMPERATURE": {"label": "LLM temperature", "type": "float", "min": 0, "max": 2},
    "SCIENTIST_LLM_MAX_TOKENS": {"label": "LLM max tokens", "type": "int", "min": 1, "max": 32768},
    "SCIENTIST_LLM_INPUT_USD_PER_MILLION": {
        "label": "输入价格 USD / 百万 token",
        "type": "float",
        "min": 0,
        "max": 10000,
    },
    "SCIENTIST_LLM_OUTPUT_USD_PER_MILLION": {
        "label": "输出价格 USD / 百万 token",
        "type": "float",
        "min": 0,
        "max": 10000,
    },
    "SCIENTIST_WEB_LOG": {"label": "Web 请求日志", "type": "bool"},
}
SECRET_SETTINGS = {key for key, spec in SETTING_SPECS.items() if spec.get("secret")}


class ApiError(Exception):
    def __init__(self, status: int, message: str, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.detail = detail


class WebApp:
    """请求之间共享的状态：runs 根目录、后台任务与运行设置。"""

    def __init__(self, runs_root: Path, settings_path: Optional[Path] = None) -> None:
        self.runs_root = Path(runs_root).resolve()
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self.settings_path = Path(
            settings_path
            or os.environ.get("SCIENTIST_SETTINGS_FILE")
            or (PROJECT_ROOT / "configs" / "runtime.local.json")
        )
        self.settings = self._load_settings()
        self._apply_settings()

    # ---------- runs ----------

    def run_dir(self, run_id: str) -> Path:
        if not RUN_ID_RE.match(run_id or ""):
            raise ApiError(400, "invalid run id", run_id)
        path = (self.runs_root / run_id).resolve()
        if not _is_within(path, self.runs_root) or not path.is_dir():
            raise ApiError(404, "run not found", run_id)
        return path

    def list_runs(self) -> List[Dict[str, Any]]:
        runs: List[Dict[str, Any]] = []
        for path in sorted(self.runs_root.iterdir(), reverse=True):
            if not path.is_dir() or not RUN_ID_RE.match(path.name):
                continue
            state_path = path / "state.json"
            if not state_path.is_file():
                continue
            # 先取 job 再读 state：job 只会在最后一轮 state 落盘之后变成 done，
            # 这样不会出现“job=done、state 还是旧值”的不一致快照。
            job = self.job_snapshot(path.name)
            try:
                state = _read_json_retry(state_path)
            except Exception:
                continue
            task = _read_task(path / "task.yaml")
            gates = _read_gates(path)
            runs.append(
                {
                    "run_id": path.name,
                    "task_id": task.get("task_id"),
                    "question": _clean(str(task.get("question") or "")),
                    "stage": state.get("stage"),
                    "status": state.get("status"),
                    "created_at": state.get("created_at"),
                    "updated_at": state.get("updated_at"),
                    "gate_verdicts": {
                        gate["stage"]: gate.get("verdict") for gate in gates
                    },
                    "workflow": state.get("workflow"),
                    "waiting_for_human": state.get("status") == "WAITING_HUMAN",
                    "job": _job_head(job),
                }
            )
        return runs

    def detail(self, run_id: str) -> Dict[str, Any]:
        run_dir = self.run_dir(run_id)
        # 先取 job 再读 state，避免读到旧的 state 却拿到已经 done 的 job。
        job = self.job_snapshot(run_id)
        state = _read_json_retry(run_dir / "state.json")
        task = _read_task(run_dir / "task.yaml")
        task_yaml = _read_text(run_dir / "task.yaml", limit=64 * 1024)
        gates = _read_gates(run_dir)
        files = _file_tree(run_dir)
        counts = _count_gate_verdicts(gates)
        research_tree = _read_tree(run_dir)
        return {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "state": state,
            "task": task,
            "task_yaml": task_yaml["content"],
            "gate_verdicts": {gate["stage"]: gate.get("verdict") for gate in gates},
            "gates": gates,
            "files": files,
            "job": job,
            "analysis": _read_analysis(run_dir),
            "budget": _read_budget(run_dir, task, state, research_tree),
            "research_tree": research_tree,
            "human_review": _read_human_review(run_dir, state, gates, research_tree),
            "workflow": state.get("workflow"),
            "metrics": {
                **counts,
                "evidence": _count_jsonl(run_dir / "literature" / "evidence.jsonl"),
                "candidates": _count_jsonl(run_dir / "literature" / "candidates.jsonl"),
                "issues": _count_jsonl(run_dir / "analysis" / "issues.jsonl"),
                "cases": _count_jsonl(run_dir / "analysis" / "cases.jsonl"),
                "factors": _count_jsonl(run_dir / "analysis" / "factors.jsonl"),
                "files": _count_files(files),
            },
        }

    # ---------- jobs ----------

    def start_job(
        self,
        run_id: str,
        mode: str,
        offline: bool,
        max_steps: int,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        run_dir = self.run_dir(run_id)
        try:
            state = orchestrator.load_state(run_dir)
        except Exception as exc:
            raise ApiError(400, "cannot read state.json", str(exc)) from exc

        if mode == "run":
            if state["status"] == "WAITING_HUMAN":
                raise ApiError(409, "run is waiting for human; use resume")
            if state["status"] != "RUNNING":
                raise ApiError(409, f"run status is {state['status']}, cannot run")
        elif mode == "resume":
            if state["status"] != "WAITING_HUMAN":
                raise ApiError(409, f"run status is {state['status']}, nothing to resume")
        else:
            raise ApiError(400, "unknown job mode", mode)

        resume_kwargs: Dict[str, Any] = {}
        if mode == "resume":
            resume_kwargs = self.apply_resume_input(run_dir, state, payload or {})

        research = state.get("workflow") == "research"
        with self._lock:
            current = self.jobs.get(run_id)
            if current and current.get("status") == "running":
                raise ApiError(409, "a job is already running for this run")
            job: Dict[str, Any] = {
                "run_id": run_id,
                "mode": mode,
                "status": "running",
                "offline": bool(offline),
                "research": research,
                "resume_kwargs": resume_kwargs,
                "started_at": now_iso(),
                "finished_at": None,
                "error": None,
                "events": [],
            }
            self.jobs[run_id] = job

        thread = threading.Thread(
            target=self._run_job,
            args=(run_dir, job, offline, max_steps),
            daemon=True,
            name=f"scientist-{run_id}",
        )
        thread.start()
        return self.job_snapshot(run_id) or {}

    def apply_resume_input(
        self, run_dir: Path, state: Dict[str, Any], body: Dict[str, Any]
    ) -> Dict[str, Any]:
        """在恢复后台任务前应用研究者提交的协议、决定或预算输入。"""
        try:
            return self._apply_resume_input(run_dir, state, body)
        except ApiError:
            raise
        except (ContractError, ValueError, RuntimeError) as exc:
            raise ApiError(400, str(exc)) from exc

    def _apply_resume_input(
        self, run_dir: Path, state: Dict[str, Any], body: Dict[str, Any]
    ) -> Dict[str, Any]:
        resume_kwargs: Dict[str, Any] = {}
        add_minutes = _nonnegative_number(body.get("add_minutes"), "add_minutes")
        add_cost = _nonnegative_number(body.get("add_cost_usd"), "add_cost_usd")
        add_cells = _nonnegative_int(body.get("add_cells"), "add_cells")
        if add_minutes:
            resume_kwargs["additional_wall_minutes"] = add_minutes
        if add_cost:
            resume_kwargs["additional_cost_usd"] = add_cost
        if add_cells:
            resume_kwargs["additional_experiment_cells"] = add_cells

        choice = str(body.get("decision") or "").strip()
        if choice:
            tree = _read_tree(run_dir)
            tree_status = tree.get("status")
            if tree_status == "SUPERVISION_BLOCKED":
                if choice != "supervision-reviewed":
                    raise ApiError(400, "Supervisor 阻断需使用 supervision-reviewed")
            elif tree.get("pending_protocol_review"):
                if choice not in {"protocol-reviewed", "stop"}:
                    raise ApiError(400, "协议待复核，请提交 protocol_answers 或 stop")
            elif isinstance(tree.get("pending_decision"), dict):
                if choice not in {"approve", "stop"}:
                    raise ApiError(400, "研究路线决定只能选择 approve 或 stop")
            from ..research.manager import apply_user_research_decision

            apply_user_research_decision(run_dir, choice)

        if body.get("protocol_answers") is not None:
            answers = body["protocol_answers"]
            if not isinstance(answers, dict):
                raise ApiError(400, "protocol_answers must be a JSON object")
            from .. import study_cli

            handle = tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8"
            )
            try:
                with handle as stream:
                    json.dump(answers, stream, ensure_ascii=False)
                study_cli._apply_protocol_answers(run_dir, Path(handle.name))
            finally:
                try:
                    os.unlink(handle.name)
                except OSError:
                    pass

        if body.get("scientific_feedback") is not None:
            feedback = body["scientific_feedback"]
            if not isinstance(feedback, dict):
                raise ApiError(400, "scientific_feedback must be a JSON object")
            from ..research.scientific_protocol import submit_scientific_feedback

            submit_scientific_feedback(run_dir, feedback)

        if body.get("dataset_answer") is not None:
            from ..research.dataset_clarification import apply_dataset_answer

            apply_dataset_answer(run_dir, body["dataset_answer"])
        return resume_kwargs

    def _run_job(
        self,
        run_dir: Path,
        job: Dict[str, Any],
        offline: bool,
        max_steps: int,
    ) -> None:
        try:
            if job["mode"] == "resume":
                orchestrator.resume(run_dir, **dict(job.get("resume_kwargs") or {}))
            research = bool(job.get("research"))
            registry = build_registry(live=not offline, research=research)
            state = orchestrator.run(
                run_dir,
                registry=registry,
                max_steps=max_steps,
                on_event=lambda event: self._append_event(job, event),
                research=research,
            )
            self._finish_job(job, "done", state=state)
        except Exception as exc:
            self._finish_job(job, "error", error=str(exc))

    def _append_event(self, job: Dict[str, Any], event: Dict[str, Any]) -> None:
        entry = dict(event)
        entry["at"] = now_iso()
        with self._lock:
            events = job.setdefault("events", [])
            events.append(entry)
            if len(events) > 400:
                del events[: len(events) - 400]

    def _finish_job(self, job: Dict[str, Any], status: str, **extra: Any) -> None:
        with self._lock:
            job["status"] = status
            job["finished_at"] = now_iso()
            job.update(extra)

    def job_snapshot(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self.jobs.get(run_id)
            if job is None:
                return None
            result = {key: value for key, value in job.items() if key != "events"}
            result["events"] = list(job.get("events") or [])[-200:]
            return result

    # ---------- writes ----------

    def create_run(self, body: Dict[str, Any]) -> Dict[str, Any]:
        task_yaml = body.get("task_yaml")
        task_path = body.get("task_path")
        dataset_snapshot: Optional[Path] = None
        if body.get("dataset_path"):
            dataset_snapshot = _resolve_project_file(str(body["dataset_path"]))
        if task_yaml:
            if not isinstance(task_yaml, str):
                raise ApiError(400, "task_yaml must be a string")
            try:
                data = yaml.safe_load(task_yaml)
            except yaml.YAMLError as exc:
                raise ApiError(400, "invalid task YAML", str(exc)) from exc
            validate_artifact("task", data, source="task.yaml")
            handle = tempfile.NamedTemporaryFile(
                "w", suffix=".yaml", delete=False, encoding="utf-8"
            )
            try:
                with handle as stream:
                    stream.write(task_yaml)
                run_dir = orchestrator.create_run(
                    Path(handle.name), self.runs_root, dataset_snapshot=dataset_snapshot
                )
            finally:
                try:
                    os.unlink(handle.name)
                except OSError:
                    pass
        elif task_path:
            path = _resolve_task_path(str(task_path))
            run_dir = orchestrator.create_run(
                path, self.runs_root, dataset_snapshot=dataset_snapshot
            )
        else:
            raise ApiError(400, "task_path or task_yaml is required")
        if body.get("research"):
            state = orchestrator.load_state(run_dir)
            state["workflow"] = "research"
            state["scientific_protocol_version"] = 1
            orchestrator.save_state(run_dir, state)
        return {"run_id": run_dir.name, "run_dir": str(run_dir)}

    def validate(self, run_id: str) -> Dict[str, Any]:
        run_dir = self.run_dir(run_id)
        counts = orchestrator.validate_artifacts(run_dir)
        return {"counts": counts, "ok": True}

    def tasks(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        seen = set()
        for root in PROJECT_TASK_ROOTS:
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*.y*ml")):
                if path.suffix.lower() not in (".yaml", ".yml"):
                    continue
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                try:
                    relative = path.relative_to(PROJECT_ROOT).as_posix()
                except ValueError:
                    relative = str(path)
                data = _read_task(path)
                items.append(
                    {
                        "path": relative,
                        "task_id": data.get("task_id"),
                        "question": _clean(str(data.get("question") or "")),
                        "domain": data.get("domain"),
                        "error": data.get("_error"),
                    }
                )
        return items

    def file(self, run_id: str, relative: str) -> Dict[str, Any]:
        run_dir = self.run_dir(run_id)
        path = _resolve_run_file(run_dir, relative)
        stat = path.stat()
        suffix = path.suffix.lower()
        is_binary = suffix in BINARY_SUFFIXES
        data = b"" if is_binary else path.read_bytes()[:MAX_TEXT_BYTES]
        result: Dict[str, Any] = {
            "path": relative.replace("\\", "/"),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "mime": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "binary": is_binary,
            "truncated": (not is_binary) and stat.st_size > len(data),
            "content": None,
            "lines": None,
        }
        if not is_binary:
            result["content"] = data.decode("utf-8", errors="replace")
            result["lines"] = result["content"].count("\n") + (1 if result["content"] else 0)
        return result

    def download_path(self, run_id: str, relative: str) -> Path:
        path = _resolve_run_file(self.run_dir(run_id), relative)
        if path.stat().st_size > MAX_DOWNLOAD_BYTES:
            raise ApiError(413, "file too large to download from the console")
        return path

    def config(self) -> Dict[str, Any]:
        return {
            "runs_root": str(self.runs_root),
            "project_root": str(PROJECT_ROOT),
            "settings_path": str(self.settings_path),
            "workflow": "research",
            "llm_configured": llm.is_configured(),
            "llm_key_configured": bool(
                (os.environ.get("SCIENTIST_LLM_API_KEY") or "").strip()
                or (os.environ.get("SCIENTIST_LLM_API_KEY_FILE") or "").strip()
            ),
            "model": os.environ.get("SCIENTIST_LLM_MODEL") or "",
        }

    # ---------- settings ----------

    def _load_settings(self) -> Dict[str, str]:
        if not self.settings_path.is_file():
            return {}
        try:
            data = read_json(self.settings_path)
        except (ContractError, OSError):
            return {}
        return {
            key: str(value)
            for key, value in data.items()
            if key in SETTING_SPECS and value is not None
        }

    def _apply_settings(self) -> None:
        for key, value in self.settings.items():
            if value == "":
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def settings_view(self) -> Dict[str, Any]:
        values = {}
        for key in SETTING_SPECS:
            if key in SECRET_SETTINGS:
                continue
            values[key] = self.settings.get(key, os.environ.get(key, ""))
        return {
            "settings": values,
            "secrets": {
                key: bool(self.settings.get(key) or os.environ.get(key))
                for key in SECRET_SETTINGS
            },
            "specs": {
                key: {
                    "label": spec.get("label", key),
                    "choices": spec.get("choices"),
                    "type": spec.get("type"),
                    "secret": bool(spec.get("secret")),
                    "min": spec.get("min"),
                    "max": spec.get("max"),
                }
                for key, spec in SETTING_SPECS.items()
            },
            "path": str(self.settings_path),
        }

    def update_settings(self, body: Dict[str, Any]) -> Dict[str, Any]:
        values = body.get("settings")
        if not isinstance(values, dict):
            raise ApiError(400, "settings object expected")
        unknown = sorted(set(values) - set(SETTING_SPECS))
        if unknown:
            raise ApiError(400, "unsupported setting(s)", unknown)

        for key, raw in values.items():
            self.settings[key] = _coerce_setting(key, raw)
        for key in values:
            value = self.settings[key]
            if value == "":
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        try:
            write_json_atomic(self.settings_path, self.settings)
        except OSError as exc:
            raise ApiError(500, "could not write settings", str(exc)) from exc
        return self.settings_view()

    # ---------- delete ----------

    def delete_run(self, run_id: str) -> Dict[str, Any]:
        run_dir = self.run_dir(run_id)
        job = self.job_snapshot(run_id)
        if job and job.get("status") == "running":
            raise ApiError(409, "run is still running", run_id)
        try:
            shutil.rmtree(run_dir)
        except OSError as exc:
            raise ApiError(500, "could not delete run", str(exc)) from exc
        self.jobs.pop(run_id, None)
        return {"deleted": run_id}

    def skills(self) -> List[Dict[str, Any]]:
        result = []
        for skill in list_skills():
            result.append(
                {
                    "name": skill.name,
                    "description": skill.description,
                    "path": str(skill.path),
                    "body": skill.body[:6000],
                }
            )
        return result


# ---------- read helpers ----------


def _read_json_retry(path: Path, attempts: int = 25) -> Dict[str, Any]:
    """Windows 并发读取/替换时短暂重试，避免轮询接口偶发 500。"""
    last_error: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            return read_json(path)
        except (OSError, ContractError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt == attempts - 1:
                raise
            time.sleep(0.01)
    raise last_error or OSError(f"cannot read {path}")


def _read_task(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"_error": str(exc)}
    return data if isinstance(data, dict) else {"_error": "top-level mapping expected"}


def _read_tree(run_dir: Path) -> Dict[str, Any]:
    path = run_dir / "research" / "tree.json"
    if not path.is_file():
        return {}
    try:
        data = read_json(path)
    except (ContractError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_human_review(
    run_dir: Path,
    state: Dict[str, Any],
    gates: List[Dict[str, Any]],
    tree: Dict[str, Any],
) -> Dict[str, Any]:
    """汇总当前 WAITING_HUMAN 需要研究者提交的结构化输入。"""
    waiting = state.get("status") == "WAITING_HUMAN"
    stage = state.get("stage")
    current_gate = next((gate for gate in gates if gate.get("stage") == stage), None)
    failed_checks = [
        check for check in (current_gate or {}).get("checks", []) if not check.get("ok")
    ]
    result: Dict[str, Any] = {
        "required": waiting,
        "type": "generic",
        "title": "继续运行",
        "reason": "",
        "stage": stage,
        "checks": failed_checks,
        "workflow": state.get("workflow"),
    }
    if not waiting:
        return result

    if tree.get("status") == "SUPERVISION_BLOCKED" and not tree.get("pending_protocol_review"):
        result.update(
            type="supervision_review",
            title="Supervisor 阻断复核",
            reason=tree.get("termination_reason") or "请复核后声明已完成 Supervisor 检查",
        )
        return result

    pending = tree.get("pending_protocol_review")
    if isinstance(pending, dict) and pending.get("hypothesis_ids"):
        form = pending.get("form")
        error = None
        if not isinstance(form, dict):
            try:
                from ..research.human_review import load_review_form

                _, form = load_review_form(run_dir)
            except (ContractError, OSError, ValueError) as exc:
                error = str(exc)
        result.update(
            type="protocol_review",
            title="人工协议复核",
            reason=str(pending.get("reason") or "候选协议需要人工复核"),
            protocol_review={
                "form_id": (form or {}).get("form_id"),
                "candidates": (form or {}).get("candidates", []),
                "answers": (form or {}).get("answers", {}),
                "error": error,
            },
        )
        return result

    if stage == "PLAN" and any(
        check.get("id") in {"SCIENTIFIC_REVIEW", "CAPABILITY_UNSUPPORTED"}
        for check in failed_checks
    ):
        records = sorted(run_dir.glob("H*/protocols/scientific-v*.json"))
        if records:
            try:
                record = read_json(records[-1])
            except (ContractError, OSError, ValueError):
                record = {}
            result.update(
                type="scientific_feedback",
                title="科学协议人工意见",
                reason="科学协议需要研究者补充决定或修订意见",
                scientific_feedback={
                    "hypothesis_id": records[-1].parent.parent.name,
                    "record_sha256": record.get("record_sha256"),
                    "record_path": records[-1].relative_to(run_dir).as_posix(),
                    "verdict": record.get("verdict"),
                    "review_reason": record.get("reason"),
                    "issues": record.get("issues", []),
                },
            )
            return result

    try:
        from ..research.dataset_clarification import load_clarification

        clarification = load_clarification(run_dir)
    except (ContractError, OSError, ValueError):
        clarification = None
    if isinstance(clarification, dict) and clarification.get("status") == "PENDING":
        result.update(
            type="dataset_clarification",
            title="数据源确认",
            reason=clarification.get("reason") or clarification.get("question") or "请确认数据源",
            dataset_clarification=clarification,
        )
        return result

    decision = tree.get("pending_decision")
    if isinstance(decision, dict) and decision.get("user_approval_required") is True:
        result.update(
            type="research_decision",
            title="研究路线决定",
            reason=decision.get("reason") or "请决定下一研究路线",
            research_decision=decision,
        )
        return result

    if tree.get("status") == "SUPERVISION_BLOCKED":
        result.update(
            type="supervision_review",
            title="Supervisor 阻断复核",
            reason=tree.get("termination_reason") or "请复核后确认继续",
        )
        return result

    try:
        from .. import study_cli

        budget_request = study_cli._budget_request(run_dir, state)
    except (ContractError, OSError, TypeError, ValueError):
        budget_request = None
    if budget_request:
        reason, values = budget_request
        result.update(
            type="budget",
            title="预算追加确认",
            reason=reason,
            budget={
                "add_minutes": values.get("additional_wall_minutes", 0),
                "add_cost_usd": values.get("additional_cost_usd", 0),
                "add_cells": values.get("additional_experiment_cells", 0),
            },
        )
        return result

    details = [
        str(check.get("detail") or "").strip() for check in failed_checks if check.get("detail")
    ]
    result["reason"] = "；".join(details) or str(tree.get("termination_reason") or "等待人工处理后继续")
    if tree.get("termination_reason"):
        result["tree_status"] = tree.get("status")
    return result


def _read_gates(run_dir: Path) -> List[Dict[str, Any]]:
    gates: List[Dict[str, Any]] = []
    for stage, filename in orchestrator.GATE_FILES.items():
        path = run_dir / "gates" / filename
        if not path.is_file():
            continue
        try:
            gate = read_json(path)
        except Exception:
            continue
        gates.append(
            {
                "stage": stage,
                "file": filename,
                "verdict": gate.get("verdict"),
                "checks": gate.get("checks") or [],
                "artifacts": gate.get("artifacts") or [],
                "frozen": gate.get("frozen"),
                "at": gate.get("at"),
            }
        )
    return gates


def _read_text(path: Path, limit: int) -> Dict[str, Any]:
    if not path.is_file():
        return {"content": "", "truncated": False}
    data = path.read_bytes()[:limit]
    return {
        "content": data.decode("utf-8", errors="replace"),
        "truncated": path.stat().st_size > len(data),
    }


def _count_gate_verdicts(gates: List[Dict[str, Any]]) -> Dict[str, int]:
    result = {"gate_pass": 0, "gate_warn": 0, "gate_fail": 0}
    for gate in gates:
        verdict = str(gate.get("verdict") or "").upper()
        if verdict == "PASS":
            result["gate_pass"] += 1
        elif verdict == "WARN":
            result["gate_warn"] += 1
        elif verdict == "FAIL":
            result["gate_fail"] += 1
    return result


def _count_jsonl(path: Path) -> int:
    if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
        return 0
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return 0


ANALYSIS_LIMIT = 200


def _read_analysis(run_dir: Path) -> Dict[str, Any]:
    """读取旧版 analysis/ 与研发工作流 H*/runs 或 experiment/runs 中的分析记录。"""
    result: Dict[str, Any] = {
        "available": False,
        "stats": None,
        "issues": [],
        "cases": [],
        "factors": [],
        "findings": [],
        "report": "",
        "experiments": [],
    }
    base = run_dir / "analysis"
    if base.is_dir():
        stats_path = base / "stats.json"
        if stats_path.is_file():
            try:
                result["stats"] = read_json(stats_path)
                result["available"] = True
            except (ContractError, OSError, ValueError):
                result["stats"] = None
        for key, name in (
            ("issues", "issues.jsonl"),
            ("cases", "cases.jsonl"),
            ("factors", "factors.jsonl"),
        ):
            path = base / name
            if path.is_file():
                result[key] = _read_jsonl(path, limit=ANALYSIS_LIMIT)
                result["available"] = True
        report = base / "report.md"
        if report.is_file():
            result["report"] = _read_text(report, limit=200 * 1024).get("content", "")
            result["available"] = True

    experiments: List[Dict[str, Any]] = []
    sample_paths = sorted({
        path.resolve()
        for pattern in (
            "experiment/runs/*/analysis/error_analysis/analysis.json",
            "H*/runs/*/analysis/error_analysis/analysis.json",
            "H*/runs/*/analysis/analysis.json",
            "experiment/runs/*/analysis/analysis.json",
        )
        for path in run_dir.glob(pattern)
        if path.is_file()
    })
    for analysis_path in sample_paths:
        try:
            analysis = read_json(analysis_path)
        except (ContractError, OSError, ValueError):
            continue
        if not isinstance(analysis, dict):
            continue
        error_dir = analysis_path.parent
        analysis_dir = error_dir if error_dir.name == "analysis" else error_dir.parent
        run_root = analysis_dir.parent
        stats_path = error_dir / "stats.json"
        stats = analysis.get("metric_diagnostics")
        if stats_path.is_file():
            try:
                stats = read_json(stats_path)
            except (ContractError, OSError, ValueError):
                pass
        if not isinstance(stats, dict):
            stats = {}
        report = _read_text(analysis_dir / "report.md", limit=200 * 1024).get("content", "")
        if not report:
            report = _read_text(error_dir / "report.md", limit=200 * 1024).get("content", "")
        cases = _read_jsonl(error_dir / "cases.jsonl")
        factors = _read_jsonl(error_dir / "factors.jsonl")
        issues = _read_jsonl(error_dir / "issues.jsonl")
        findings = analysis.get("findings") if isinstance(analysis.get("findings"), list) else []
        experiments.append({
            "run_id": analysis.get("run_id") or run_root.name,
            "experiment_id": analysis.get("experiment_id"),
            "hypothesis_id": analysis.get("hypothesis_id"),
            "experiment_kind": stats.get("experiment_kind"),
            "primary_metric": stats.get("primary_metric") or analysis.get("primary_metric"),
            "seed_count": stats.get("seed_count"),
            "analysis_path": analysis_path.relative_to(run_dir).as_posix(),
            "analysis_plan": stats.get("analysis_plan") or {},
            "metrics": stats.get("metrics") or {},
            "findings": findings,
            "cases": cases,
            "factors": factors,
            "issues": issues,
            "limitations": analysis.get("limitations") or stats.get("limitations") or [],
            "report": report,
            "created_at": analysis.get("created_at") or stats.get("generated_at"),
        })
    if experiments:
        result["available"] = True
        result["experiments"] = experiments
        result["stats"] = {"primary_metric": experiments[-1].get("primary_metric"),
                           "hypotheses": []}
        # 兼容旧模板计数：聚合最新研究布局的 findings/cases/factors。
        result["findings"] = [row for exp in experiments for row in exp["findings"]]
        result["cases"] = [row for exp in experiments for row in exp["cases"]]
        result["factors"] = [row for exp in experiments for row in exp["factors"]]
        result["issues"] = [row for exp in experiments for row in exp["issues"]]
        reports = [exp["report"] for exp in experiments if exp.get("report")]
        result["report"] = "\n\n".join(reports)
    return result


def _read_budget(
    run_dir: Path,
    task: Dict[str, Any],
    state: Dict[str, Any],
    tree: Dict[str, Any],
) -> Dict[str, Any]:
    """统一返回有效预算上限与实际用量，兼容旧 state 与 research 账本。"""
    from ..research.budget import active_wall_seconds, effective_task

    try:
        effective = effective_task(run_dir, dict(task))["budget"]
    except (ContractError, OSError, TypeError, ValueError):
        effective = dict(task.get("budget") or {})
    raw_used = state.get("budget_used") if isinstance(state.get("budget_used"), dict) else {}
    ledger = None
    ledger_path = run_dir / "research" / "llm_budget.json"
    if ledger_path.is_file():
        try:
            ledger = _read_json_retry(ledger_path)
        except (ContractError, OSError, ValueError):
            ledger = None
    tree_budget = tree.get("budget") if isinstance(tree.get("budget"), dict) else {}
    if state.get("workflow") == "research" or ledger is not None or tree_budget:
        try:
            wall_minutes = round(active_wall_seconds(state) / 60.0, 4)
        except (ContractError, KeyError, OSError, TypeError, ValueError):
            wall_minutes = raw_used.get("wall_minutes", 0)
        used = {
            "llm_calls": (ledger or {}).get("calls", raw_used.get("llm_calls", 0)),
            "tool_calls": raw_used.get("tool_calls", 0),
            "cost_usd": (ledger or {}).get("cost_usd", raw_used.get("cost_usd", 0.0)),
            "wall_minutes": wall_minutes,
            "experiment_cells": tree_budget.get("cells_used", 0),
        }
    else:
        used = {
            "llm_calls": raw_used.get("llm_calls", 0),
            "tool_calls": raw_used.get("tool_calls", 0),
            "cost_usd": raw_used.get("cost_usd", 0.0),
            "wall_minutes": raw_used.get("wall_minutes", 0),
            "experiment_cells": 0,
        }
    amendments = None
    amendment_path = run_dir / "research" / "budget_amendments.json"
    if amendment_path.is_file():
        try:
            amendments = _read_json_retry(amendment_path)
        except (ContractError, OSError, ValueError):
            amendments = None
    return {
        "effective": effective,
        "used": used,
        "ledger": ledger,
        "amendments": amendments,
        "tree_budget": tree_budget,
    }


def _read_jsonl(path: Path, limit: int = ANALYSIS_LIMIT) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if len(rows) >= limit:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return rows
    return rows


def _file_tree(root: Path) -> Dict[str, Any]:
    def walk(path: Path, relative: str) -> Dict[str, Any]:
        if path.is_file():
            stat = path.stat()
            return {
                "type": "file",
                "name": path.name,
                "path": relative,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "ext": path.suffix.lower(),
            }
        children = []
        try:
            entries = sorted(
                path.iterdir(), key=lambda item: (item.is_file(), item.name.lower())
            )
        except OSError:
            entries = []
        for entry in entries:
            if entry.name in ("__pycache__",) or entry.name.endswith(".tmp"):
                continue
            child_rel = f"{relative}/{entry.name}" if relative else entry.name
            children.append(walk(entry, child_rel))
        return {
            "type": "dir",
            "name": path.name,
            "path": relative,
            "children": children,
        }

    return walk(root, "")


def _count_files(node: Dict[str, Any]) -> int:
    if node.get("type") == "file":
        return 1
    return sum(_count_files(child) for child in node.get("children") or [])


def _job_head(job: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not job:
        return None
    return {
        "status": job.get("status"),
        "mode": job.get("mode"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
    }


def _clean(text: str) -> str:
    return " ".join(text.split())


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _resolve_run_file(run_dir: Path, relative: str) -> Path:
    relative = (relative or "").replace("\\", "/").lstrip("/")
    if not relative:
        raise ApiError(400, "path is required")
    if any(part == ".." for part in relative.split("/")):
        raise ApiError(400, "path traversal is not allowed")
    path = (run_dir / relative).resolve()
    if not _is_within(path, run_dir):
        raise ApiError(403, "path is outside the run directory")
    if not path.is_file():
        raise ApiError(404, "file not found", relative)
    return path


def _resolve_task_path(value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    candidate = candidate.resolve()
    if not _is_within(candidate, PROJECT_ROOT):
        raise ApiError(403, "task file must be inside the project directory")
    if candidate.suffix.lower() not in (".yaml", ".yml"):
        raise ApiError(400, "task file must be a .yaml/.yml file")
    if not candidate.is_file():
        raise ApiError(404, "task file not found", value)
    return candidate


def _resolve_project_file(value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    candidate = candidate.resolve()
    if not _is_within(candidate, PROJECT_ROOT):
        raise ApiError(403, "file must be inside the project directory")
    if not candidate.is_file():
        raise ApiError(404, "file not found", value)
    return candidate


def _nonnegative_number(raw: Any, name: str) -> float:
    if raw in (None, ""):
        return 0.0
    if isinstance(raw, bool):
        raise ApiError(400, f"{name} must be a non-negative number")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, f"{name} must be a non-negative number") from exc
    if not math.isfinite(value) or value < 0:
        raise ApiError(400, f"{name} must be a non-negative number")
    return value


def _nonnegative_int(raw: Any, name: str) -> int:
    if raw in (None, ""):
        return 0
    if isinstance(raw, bool):
        raise ApiError(400, f"{name} must be a non-negative integer")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, f"{name} must be a non-negative integer") from exc
    if not math.isfinite(value) or value < 0 or not value.is_integer():
        raise ApiError(400, f"{name} must be a non-negative integer")
    return int(value)


# ---------- HTTP ----------


class ApiHandler(BaseHTTPRequestHandler):
    app: WebApp

    server_version = "AIScientistConsole/0.1"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if os.environ.get("SCIENTIST_WEB_LOG"):
            super().log_message(fmt, *args)

    def _dispatch(self, method: str) -> None:
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)

            if method == "GET" and path in ("/", "/index.html"):
                self._serve_static("index.html")
                return
            if method == "GET" and path.startswith("/static/"):
                self._serve_static(path[len("/static/") :])
                return
            if not path.startswith("/api/"):
                raise ApiError(404, "not found", path)

            parts = [item for item in path.strip("/").split("/") if item]
            if method == "GET" and parts == ["api", "config"]:
                self._json(self.app.config())
                return
            if method == "GET" and parts == ["api", "settings"]:
                self._json(self.app.settings_view())
                return
            if method == "POST" and parts == ["api", "settings"]:
                body = self._read_json_body()
                self._json(self.app.update_settings(body))
                return
            if method == "GET" and parts == ["api", "runs"]:
                self._json({"runs": self.app.list_runs()})
                return
            if method == "POST" and parts == ["api", "runs"]:
                body = self._read_json_body()
                result = self.app.create_run(body)
                self._json(result, status=201)
                return
            if method == "GET" and parts == ["api", "tasks"]:
                self._json({"tasks": self.app.tasks()})
                return
            if method == "GET" and parts == ["api", "skills"]:
                self._json({"skills": self.app.skills()})
                return
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "runs":
                run_id = parts[2]
                if method == "GET" and len(parts) == 3:
                    self._json(self.app.detail(run_id))
                    return
                if method == "DELETE" and len(parts) == 3:
                    self._json(self.app.delete_run(run_id))
                    return
                if len(parts) == 4:
                    action = parts[3]
                    if method == "GET" and action == "file":
                        relative = (query.get("path") or [""])[0]
                        if (query.get("download") or [""])[0] in ("1", "true"):
                            self._download(run_id, relative)
                        else:
                            self._json(self.app.file(run_id, relative))
                        return
                    if method == "POST" and action == "run":
                        body = self._read_json_body()
                        job = self.app.start_job(
                            run_id,
                            "run",
                            bool(body.get("offline", False)),
                            _max_steps(body),
                        )
                        self._json({"job": job}, status=202)
                        return
                    if method == "POST" and action == "resume":
                        body = self._read_json_body()
                        job = self.app.start_job(
                            run_id,
                            "resume",
                            bool(body.get("offline", False)),
                            _max_steps(body),
                            body,
                        )
                        self._json({"job": job}, status=202)
                        return
                    if method == "POST" and action == "validate":
                        self._json(self.app.validate(run_id))
                        return
            raise ApiError(404, "not found", self.path)
        except ApiError as exc:
            payload = {"error": exc.message}
            if exc.detail is not None:
                payload["detail"] = exc.detail
            self._json(payload, status=exc.status)
        except ContractError as exc:
            self._json({"error": str(exc)}, status=400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # pragma: no cover - 兜底，避免把 traceback 发给浏览器
            self._json({"error": "internal error", "detail": str(exc)}, status=500)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            raise ApiError(413, "request body is too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "invalid JSON body", str(exc)) from exc
        if not isinstance(data, dict):
            raise ApiError(400, "JSON object expected")
        return data

    def _serve_static(self, relative: str) -> None:
        relative = relative.replace("\\", "/").lstrip("/")
        if not relative or any(part == ".." for part in relative.split("/")):
            raise ApiError(404, "not found")
        path = (STATIC_DIR / relative).resolve()
        if not _is_within(path, STATIC_DIR) or not path.is_file():
            raise ApiError(404, "not found")
        content_type = {
            ".js": "application/javascript",
            ".css": "text/css",
            ".html": "text/html",
            ".svg": "image/svg+xml",
        }.get(path.suffix.lower())
        content_type = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in (
            "application/javascript",
            "application/json",
            "image/svg+xml",
        ):
            content_type += "; charset=utf-8"
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _download(self, run_id: str, relative: str) -> None:
        path = self.app.download_path(run_id, relative)
        data = path.read_bytes()
        filename = path.name.replace('"', "")
        ascii_name = filename if filename.isascii() else f"download{path.suffix}"
        disposition = (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(filename)}"
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", disposition)
        self._security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _json(self, data: Any, status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'",
        )


def _max_steps(body: Dict[str, Any]) -> int:
    try:
        value = int(body.get("max_steps", 100))
    except (TypeError, ValueError):
        value = 100
    return max(1, min(value, 500))


def _coerce_setting(key: str, raw: Any) -> str:
    spec = SETTING_SPECS[key]
    if isinstance(raw, bool):
        text = "true" if raw else "false"
    elif raw is None:
        text = ""
    else:
        text = str(raw).strip()
    if "\n" in text or "\r" in text:
        raise ApiError(400, f"invalid value for {key}")
    if text == "":
        return ""
    if spec.get("choices") and text not in spec["choices"]:
        raise ApiError(400, f"invalid value for {key}", spec["choices"])
    kind = spec.get("type")
    if kind == "bool":
        lowered = text.lower()
        if lowered in ("1", "true", "yes", "on"):
            return "true"
        if lowered in ("0", "false", "no", "off"):
            return "false"
        raise ApiError(400, f"invalid boolean for {key}")
    if kind in ("int", "float"):
        try:
            number = float(text)
        except ValueError as exc:
            raise ApiError(400, f"invalid number for {key}") from exc
        if not math.isfinite(number):
            raise ApiError(400, f"invalid number for {key}")
        if kind == "int" and not number.is_integer():
            raise ApiError(400, f"integer expected for {key}")
        minimum, maximum = spec.get("min"), spec.get("max")
        if minimum is not None and number < minimum:
            raise ApiError(400, f"{key} must be >= {minimum}")
        if maximum is not None and number > maximum:
            raise ApiError(400, f"{key} must be <= {maximum}")
        return str(int(number)) if kind == "int" else str(number)
    if len(text) > 1000:
        raise ApiError(400, f"{key} is too long")
    return text


def create_server(
    runs_root: Path,
    host: str = "127.0.0.1",
    port: int = 8800,
    settings_path: Optional[Path] = None,
) -> ThreadingHTTPServer:
    app = WebApp(Path(runs_root), settings_path=settings_path)
    handler = type("BoundApiHandler", (ApiHandler,), {"app": app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    server.app = app  # type: ignore[attr-defined]
    return server


def serve(
    runs_root: Path,
    host: str = "127.0.0.1",
    port: int = 8800,
    open_browser: bool = False,
) -> None:
    server = create_server(runs_root, host=host, port=port)
    actual_port = server.server_address[1]
    url_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{url_host}:{actual_port}"
    print(f"AI Scientist console: {url}")
    print(f"runs root: {Path(runs_root).resolve()}")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
